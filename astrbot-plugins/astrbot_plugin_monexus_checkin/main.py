"""MoNexus 签到机器人插件 — AstrBot。

SPEC-CHAT-BOT-001 的机器人侧实现。能力：
  1. /绑定 <邮箱> + /确认   —— 群内两步绑定，全程不离开 QQ
  2. 签到 / 打卡            —— 私聊或群聊签到（群聊需 @机器人）
  3. 我的积分               —— 查积分余额 + 会员等级 + 今日签到状态
  4. /解绑                  —— 解除绑定
  5. /检查配置              —— 诊断地址、密钥、后端通道（管理员）
  6. 定时催签               —— 每天定点私聊今日未签到的已绑定用户

设计约束（与后端契约必须严格一致）：
  - 所有请求走 POST /api/bot/*，用 HMAC-SHA256 签名
  - 签名串 = 按 key 字典序拼 `k=v&k=v`，值不做 URL 编码
  - 参与签名的字段：请求体所有字段 + timestamp + _path
  - 头部：X-Bot-Sign / X-Bot-Timestamp；时间戳容差 ±5 分钟
  - 请求体绝不携带 userId —— 身份由后端用 platformId 反查绑定表

QQ 号必须当字符串处理：18 位以上的 QQ 号超出 JS/Python 数字安全范围，
一旦被解析成 int 再拿去签名，必然与后端对不上。

API 依据（均为 AstrBot 源码核实，非推测）：
  - Star 基类签名: astrbot/core/star/base.py `__init__(context, config=None)`
  - 生命周期钩子: star_manager.py 调用 `initialize()` / `terminate()`
  - 主动消息: context.send_message(session, message_chain)
      其中 session 为 unified_msg_origin 字符串，
      格式 `{platform_id}:{MessageType.value}:{session_id}`（message_session.py）
  - 定时任务: context.cron_manager.add_basic_job(...)（cron/manager.py）
      ⚠️ Context 上**没有** get_scheduler()，这是常见误传
  - 权限: from astrbot.api.event.filter import permission_type, PermissionType
  - 平台名: event.get_platform_name() 返回适配器名（如 aiocqhttp），
      非业务平台名，需映射；event.get_platform_id() 返回实例 id
"""

from datetime import datetime, timedelta, timezone
import asyncio
import hashlib
import hmac
import json
import re
import time

import aiohttp



from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star, register

PLUGIN_NAME = "astrbot_plugin_monexus_checkin"

# 适配器名 → 业务平台名，用于后端 (platform, platformId) 复合键。
# 注意 get_platform_name() 返回的是适配器名："aiocqhttp" 而非 "qq"。
# 若原样上报，QQ 侧会以 aiocqhttp 落库，日后换 NapCat/Lagrange 等适配器
# 会导致既有绑定全部失效，因此这里做一次归一化。
ADAPTER_TO_PLATFORM = {
    "aiocqhttp": "qq",
    "onebot": "qq",
    "onebotv11": "qq",
    "qq_official": "qq",
    "qq_official_webhook": "qq",
    "telegram": "telegram",
    "discord": "discord",
    "kook": "kook",
    "lark": "lark",
    "dingtalk": "dingtalk",
    "slack": "slack",
}

# 记录用户 UMO 的 KV key，供定时催签主动发消息使用。
_UMO_KEY_PREFIX = "umo:"


@register(
    PLUGIN_NAME,
    "MoNexus",
    "MoNexus 积分平台签到：账号绑定、群/私聊签到领纽粒、双余额与等级查询、定时催签",
    "1.3.0",
)
class MoNexusCheckin(Star):
    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context, config)
        self.config = config or {}

        self.api_base = str(self.config.get("api_base", "")).rstrip("/")
        self.secret = str(self.config.get("bot_secret", ""))
        # 仅作为「事件读不到平台信息」时的兜底，正常路径走 _platform(event)。
        self.platform_override = str(self.config.get("platform", "")).strip().lower()

        self.reminder_enabled = bool(self.config.get("reminder_enabled", True))
        self.reminder_hour = int(self.config.get("reminder_hour", 21))
        self.reminder_minute = int(self.config.get("reminder_minute", 0))
        self.reminder_message = str(
            self.config.get(
                "reminder_message",
                "今天还没签到哦，回复「签到」即可领取纽粒～",
            )
            or "今天还没签到哦，回复「签到」即可领取纽粒～"
        )
        self.group_at_required = bool(self.config.get("group_at_required", True))

        self._reminder_job_id: str | None = None

        if not self.api_base or not self.secret:
            logger.warning(
                "[MoNexus] api_base / bot_secret 未配置，插件不会生效。"
                "请到插件配置面板填写后端地址与 BOT_SHARED_SECRET。"
            )

    # ── 生命周期 ────────────────────────────────────────────────────────

    async def initialize(self):
        """插件加载时注册定时催签任务。

        AstrBot 在插件加载完成后调用此钩子（star_manager.py）。
        用 initialize 而不是 __init__，因为 __init__ 时 cron_manager 可能
        尚未就绪，且 __init__ 里不能 await。
        """
        if not (self.reminder_enabled and self._ready()):
            return
        try:
            job = await self.context.cron_manager.add_basic_job(
                name="MoNexus 每日催签",
                cron_expression=f"{self.reminder_minute} {self.reminder_hour} * * *",
                handler=self._remind_unchecked,
                description="私聊提醒今日未签到的已绑定用户",
                persistent=False,
            )
            self._reminder_job_id = getattr(job, "job_id", None)
            logger.info(
                f"[MoNexus] 定时催签已注册：每天 "
                f"{self.reminder_hour:02d}:{self.reminder_minute:02d}"
            )
        except Exception as exc:  # noqa: BLE001 - 注册失败不应影响其他功能
            logger.error(f"[MoNexus] 定时催签注册失败: {exc}")

    async def terminate(self):
        """插件卸载时移除定时任务，避免热重载后重复注册。"""
        job_id = self._reminder_job_id
        if not job_id:
            return
        try:
            await self.context.cron_manager.delete_job(job_id)
            logger.info("[MoNexus] 定时任务已清理。")
        except Exception as exc:  # noqa: BLE001 - 已删除或未注册都无需处理
            logger.debug(f"[MoNexus] 清理定时任务: {exc}")

    # ── 基础设施 ────────────────────────────────────────────────────────

    def _ready(self) -> bool:
        return bool(self.api_base and self.secret)

    @staticmethod
    def _sign_payload(params: dict) -> str:
        """按字典序拼签名串；跳过 None，且不包含 sign 自身。"""
        keys = sorted(k for k, v in params.items() if k != "sign" and v is not None)
        return "&".join(f"{k}={params[k]}" for k in keys)

    def _sign(self, params: dict) -> tuple[str, int]:
        ts = int(time.time() * 1000)
        signed = dict(params)
        signed["timestamp"] = ts
        payload = self._sign_payload(signed)
        digest = hmac.new(
            self.secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256
        ).hexdigest()
        return digest, ts

    async def _call(self, path: str, payload: dict) -> dict:
        """POST /api/bot{path}，带 HMAC 签名。失败返回含 _error 的字典。"""
        if not self._ready():
            return {"_error": "插件未配置 api_base / bot_secret", "_status": None}

        body = dict(payload)
        url = f"{self.api_base}/api/bot{path}"

        timeout = aiohttp.ClientTimeout(total=15)
        last_exc = None
        # 网络抖动（DNS/连接被重置）在 NAS + Cloudflare 场景常见，重试 3 次。
        # 注意：每次重试都必须重新签名，服务端有 anti-replay（同签名只认一次），
        # 且响应体必须在 async with 内读完，否则 resp 关闭后 await 会 Connection closed。
        for attempt in range(3):
            sign, ts = self._sign({**body, "_path": path})
            headers = {
                "Content-Type": "application/json",
                "X-Bot-Sign": sign,
                "X-Bot-Timestamp": str(ts),
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
            }
            try:
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    async with session.post(
                        url, json=body, headers=headers
                    ) as resp:
                        text = await resp.text()
                        status = resp.status
                last_exc = None
            except asyncio.TimeoutError:
                return {"_error": "请求超时，请稍后再试", "_status": None}
            except Exception as exc:  # noqa: BLE001 - 网络异常重试
                last_exc = exc
                logger.warning(
                    f"[MoNexus] {path} 第 {attempt + 1} 次失败: "
                    f"{type(exc).__name__}: {exc}"
                )
                if attempt < 2:
                    await asyncio.sleep(1.5 * (attempt + 1))
                continue

            if status >= 400:
                try:
                    detail = json.loads(text)
                    msg = detail.get("error", {}).get("message", text)
                    code = detail.get("error", {}).get("code", "")
                except Exception:  # noqa: BLE001
                    msg, code = text, ""
                logger.warning(f"[MoNexus] {path} -> {status}: {msg}")
                if code == "RATE_LIMITED":
                    msg = f"查询太频繁，{msg.split('请')[-1] if '请' in msg else '请稍后再试'}"
                return {"_error": msg, "_status": status, "_code": code}
            data = json.loads(text) if text else {}
            if isinstance(data, dict):
                data["_status"] = status
            return data

        logger.error(f"[MoNexus] {path} 请求失败: {last_exc}")
        return {"_error": "服务暂时不可用，请稍后再试", "_status": None}

    def _suppress_llm(self, event: AstrMessageEvent):
        """阻止 AstrBot 对这条消息再调用 LLM 生成回复。

        ⚠️ 这是必需的一步，否则群里 @机器人 发「签到」会收到两条回复：
        一条来自本插件，另一条是 LLM 的自由发挥。

        原因（依据 AstrBot 源码，process_stage/stage.py:53-60）：
            if (not event._has_send_oper       # ① 没发送过消息
                and event.is_at_or_wake_command  # ② 被 @ 或唤醒
                and not event.call_llm):         # ③ 未禁止 LLM
                ...调用 LLM

        本插件用 `yield event.plain_result(...)` 回复，它经 call_handler 只调用
        `event.set_result()`，**不会**设置 `_has_send_oper`——该标志只在
        `event.send()` 里置位，而 `event.send()` 发生在最后的 RespondStage，
        晚于此处判断。因此 ① 恒为真，② 在群聊 @ 时也为真，条件自然成立。

        ⚠️ 参数语义与直觉相反：传 True 表示"禁止调用 LLM"。
        源码实现是 `self.call_llm = call_llm`，而判断处用的是
        `not event.call_llm`，所以只有传 True 才能让判断为假。
        传 False 反而会放行 LLM。

        为什么不改用 event.stop_event()：它会让 PipelineScheduler 在下一个
        yield 点 break（scheduler.py:55-61），导致多次 yield 的处理器只有
        第一条消息能发出去。本插件的签到结果与积分查询都是多行输出，
        用 stop_event 会静默丢消息。
        """
        try:
            event.should_call_llm(True)
        except Exception as exc:  # noqa: BLE001 - 旧版本无此方法时降级
            logger.debug(f"[MoNexus] 无法禁用 LLM 回复: {exc}")

    def _uid(self, event: AstrMessageEvent) -> str:
        """平台账号标识，强制字符串化以保住长 QQ 号的精度。"""
        return str(event.get_sender_id())

    def _platform(self, event: AstrMessageEvent) -> str:
        """当前事件来自哪个业务平台，用于后端 (platform, platformId) 复合键。

        不能直接用 get_platform_name()：它返回**适配器名**（如 "aiocqhttp"），
        需要映射成稳定的业务平台名（"qq"），否则换适配器会让老绑定失效。

        也不能用配置里写死的值：同一实例可同时挂 QQ 与 TG 适配器，写死 'qq'
        会让 TG 用户以 (qq, <tg_id>) 查询绑定表——若某个 TG 用户 ID 与某个
        QQ 号数值相同，就会命中别人的账号，积分记到他人名下。
        """
        raw = ""
        for getter in ("get_platform_name", "get_platform_id"):
            fn = getattr(event, getter, None)
            if not callable(fn):
                continue
            try:
                raw = str(fn() or "").strip().lower()
            except Exception:  # noqa: BLE001 - 各适配器实现差异
                raw = ""
            if raw:
                break

        if raw:
            return ADAPTER_TO_PLATFORM.get(raw, raw)
        return self.platform_override or "qq"

    def _conversation_type(self, event: AstrMessageEvent) -> str:
        """会话类型，只可能是 "private" 或 "group"。

        后端据此决定商品视角：只有 private 才可能拿到 member。
        因此这里**必须**读真实事件，不能让用户用命令参数覆盖——
        否则任何人都能在群里发「搜索 xx group=false」骗到 member 内容，
        再让整个群看到。

        判定失败时返回 "group"（权限更小的一侧）：把私聊误判成群聊
        只是少看几个商品，把群聊误判成私聊则是把受限商品发进群里。
        """
        try:
            return "private" if event.is_private_chat() else "group"
        except Exception as exc:  # noqa: BLE001 - 适配器实现差异
            logger.debug(f"[MoNexus] 无法判定会话类型，按群聊处理: {exc}")
            return "group"

    def _identity(self, event: AstrMessageEvent) -> dict:
        """商品接口的身份三元组：platform + platformId + conversationType。

        三者都必须由服务端参与签名校验（HMAC 覆盖整个 body + _path），
        且都必须取自真实消息事件。缺任何一个字段，后端都会按 guest 处理。
        """
        return {
            "platform": self._platform(event),
            "platformId": self._uid(event),
            "conversationType": self._conversation_type(event),
        }

    # ── UMO 记录（供定时催签主动发消息） ────────────────────────────────

    async def _remember_umo(self, event: AstrMessageEvent):
        """记录用户的 unified_msg_origin，供日后主动私聊。

        为什么必须记录而不能临时构造：UMO 的第一段是 platform_id，即用户在
        AstrBot 配置里为该适配器实例填写的 id（platform_metadata.py: id 字段
        来自 config），并非固定的 "aiocqhttp"。插件无法凭空推断这个值，
        因此只能在用户交互时把它连同 UMO 一起存下来。

        只记录私聊会话：催签走私聊，群聊 UMO 发过去会成为群消息。
        """
        if not event.is_private_chat():
            return
        try:
            await self.put_kv_data(
                f"{_UMO_KEY_PREFIX}{self._uid(event)}", event.unified_msg_origin
            )
        except Exception as exc:  # noqa: BLE001 - 记录失败不影响主流程
            logger.debug(f"[MoNexus] 记录 UMO 失败: {exc}")

    async def _umo_for(self, platform_id: str) -> str | None:
        try:
            return await self.get_kv_data(f"{_UMO_KEY_PREFIX}{platform_id}", None)
        except Exception:  # noqa: BLE001
            return None

    # ── 输入校验 ────────────────────────────────────────────────────────

    # 与后端 zod `.email()` 同量级的宽松校验。刻意不比后端更严——
    # 插件比后端严会挡掉合法邮箱；比后端松则后端仍会兜住。
    # 这里的目的不是替代后端校验，而是拦下「明显不是邮箱」的输入，换成
    # 人能看懂的提示：后端对未注册邮箱是**静默返回成功**的（防账号枚举），
    # 用户打错字时既收不到信也看不到错误，极易困惑。
    EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$")

    @classmethod
    def validate_email(cls, raw: str) -> tuple[str | None, str | None]:
        """返回 (规范化邮箱, 错误提示)，二者必有一个为 None。

        规范化与后端 normalizedEmailSchema 保持一致：trim → lowercase。
        邮箱本身大小写不敏感，统一后可避免「大小写不同就是另一个账号」的误解。
        """
        if not raw:
            return None, None

        email = raw.strip()
        if not email:
            return None, None
        if " " in email or "\t" in email:
            return None, "邮箱不能包含空格，请只发送一个邮箱地址"
        if email.count("@") == 0:
            return None, "这不是邮箱地址。正确格式：/绑定 you@example.com"
        if email.count("@") > 1:
            return None, "邮箱里只能有一个 @，请检查是否多打或少打了"
        if email.startswith("@") or email.endswith("@"):
            return None, "@ 前后都要有内容，正确格式：/绑定 you@example.com"

        _local, _, domain = email.partition("@")
        if "." not in domain:
            return None, f"域名部分「{domain}」不完整，正确格式如 you@example.com"
        if domain.startswith(".") or domain.endswith(".") or ".." in domain:
            return None, "域名里有点号位置不对，请检查是否多打了点"

        if len(email) > 254:
            return None, "邮箱地址过长"

        email = email.lower()
        if not cls.EMAIL_RE.match(email):
            return None, "邮箱格式不正确，正确格式：/绑定 you@example.com"

        return email, None

    @staticmethod
    def _format_shanghai_date(raw: str | None) -> str:
        """将 ISO 时间戳格式化为北京时间 YYYY-MM-DD，解析失败返回空串。"""
        if not raw or not isinstance(raw, str):
            return ""
        text = raw.strip()
        if not text:
            return ""
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            shanghai = timezone(timedelta(hours=8))
            return dt.astimezone(shanghai).strftime("%Y-%m-%d")
        except Exception:  # noqa: BLE001
            return text[:10] if len(text) >= 10 else text

    @staticmethod
    def _mask_secret(secret: str) -> str:
        """密钥只露首尾各 2 位，避免在群里被看全。"""
        if len(secret) <= 4:
            return "****"
        return f"{secret[:2]}...{secret[-2:]} (长度 {len(secret)})"

    # ── 命令：检查配置 ──────────────────────────────────────────────────

    @filter.command("检查配置")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def check_config(self, event: AstrMessageEvent):
        """诊断机器人配置：地址、密钥、后端通道是否都正常。"""
        self._suppress_llm(event)
        lines: list[str] = []
        ok = True

        if not self.api_base:
            ok = False
            lines.append("❌ api_base 未填写")
        else:
            lines.append(f"✅ api_base = {self.api_base}")

        if not self.secret:
            ok = False
            lines.append("❌ bot_secret 未填写")
        else:
            lines.append(f"✅ bot_secret = {self._mask_secret(self.secret)}")

        if not ok:
            lines.append("")
            lines.append("请到 AstrBot 插件配置面板补齐后重试。")
            yield event.plain_result("\n".join(lines))
            return

        # 向后端发只读探测请求：用未绑定的探针 ID 调 /profile，后端直接返回
        # {bound:false} 就结束，不写库、无副作用。
        probe_id = f"__config_probe__{int(time.time())}"
        result = await self._call(
            "/profile", {"platform": self._platform(event), "platformId": probe_id}
        )

        status = result.get("_status")
        if status is None:
            ok = False
            err = result.get("_error", "未知错误")
            if "超时" in err:
                lines.append(f"❌ 连接超时：{self.api_base} 无法访问，检查域名与网络")
            else:
                lines.append(f"❌ 请求失败：{err}")
        elif status == 503:
            ok = False
            lines.append("❌ 后端返回 503：服务端没读到 BOT_SHARED_SECRET")
            lines.append("   请在服务端 .env 配置该变量并重启后端")
        elif status == 401:
            ok = False
            msg = result.get("_error", "")
            if "过期" in msg:
                lines.append("❌ 签名被拒：服务器时钟偏移超过 5 分钟，请校准 NTP")
            else:
                lines.append("❌ 签名校验失败：两边密钥不一致")
                lines.append("   请确认插件面板的 bot_secret 与服务端 .env 的")
                lines.append("   BOT_SHARED_SECRET 完全相同（注意首尾空格）")
        elif status == 200:
            lines.append("✅ 后端连通且签名验证通过")
            lines.append("")
            lines.append("配置正常，用户可以开始 /绑定 了。")
        else:
            ok = False
            lines.append(f"❌ 后端返回异常状态 {status}：{result.get('_error', '')}")

        yield event.plain_result("\n".join(lines))

    # ── 命令：绑定 / 解绑 ───────────────────────────────────────────────

    @filter.command("绑定")
    async def bind(self, event: AstrMessageEvent, email: str = ""):
        """绑定站内账号：/绑定 you@example.com"""
        self._suppress_llm(event)
        await self._remember_umo(event)

        raw = (email or "").strip()
        if not raw:
            yield event.plain_result(
                "用法：/绑定 <注册邮箱>\n"
                "例：/绑定 you@example.com\n"
                "我们会往该邮箱发送 6 位验证码，收到后发送：/确认 <验证码>"
            )
            return

        # 本地先做格式校验，把打错字的情况当场拦下并给出提示。
        normalized, err = self.validate_email(raw)
        if err:
            yield event.plain_result(f"❌ {err}\n\n你发送的内容：{raw}")
            return

        result = await self._call(
            "/bind/request",
            {
                "platform": self._platform(event),
                "platformId": self._uid(event),
                "email": normalized,
            },
        )
        if "_error" in result:
            yield event.plain_result(f"❌ 发送失败：{result['_error']}")
            return

        # 后端对「邮箱未注册」也返回成功，避免账号枚举。因此这里的措辞必须
        # 对任何邮箱都成立，且不能暗示该邮箱是否存在——否则攻击者可据响应
        # 差异批量探测哪些邮箱注册过（撞库）。
        yield event.plain_result(
            "📮 验证码已发送\n"
            "\n"
            "如果该邮箱是你的注册邮箱，几秒内就能收到；\n"
            "没收到的话，可以看看垃圾箱，或确认一下邮箱有没有填错。\n"
            "\n"
            "收到后请发送：/确认 <6 位验证码>"
        )

    @filter.command("确认")
    async def confirm(self, event: AstrMessageEvent, code: str = ""):
        """确认绑定：/确认 123456"""
        self._suppress_llm(event)
        await self._remember_umo(event)

        code = (code or "").strip()
        if not code:
            yield event.plain_result("用法：/确认 <6 位验证码>")
            return

        result = await self._call(
            "/bind/confirm",
            {
                "platform": self._platform(event),
                "platformId": self._uid(event),
                "code": code,
            },
        )
        if "_error" in result:
            yield event.plain_result(f"❌ 绑定失败：{result['_error']}")
            return

        nickname = result.get("nickname") or f"用户{result.get('userId')}"
        yield event.plain_result(
            f"🎉 绑定成功，欢迎 {nickname}！\n"
            "\n"
            "现在可以：\n"
            "  发送「签到」领取每日纽粒\n"
            "  发送「我的积分」查看通用积分、纽粒与等级"
        )

    @filter.command("解绑")
    async def unbind(self, event: AstrMessageEvent):
        """解除 QQ 与站内账号的绑定。"""
        self._suppress_llm(event)
        result = await self._call(
            "/unbind",
            {"platform": self._platform(event), "platformId": self._uid(event)},
        )
        if "_error" in result:
            yield event.plain_result(f"❌ 解绑失败：{result['_error']}")
            return
        if not result.get("unbound"):
            yield event.plain_result("ℹ️ 当前账号尚未绑定，无需解绑。")
            return
        yield event.plain_result(
            "👋 已解绑\n"
            "\n"
            "如需重新绑定，请发送：/绑定 <注册邮箱>"
        )

    # ── 命令：签到 ──────────────────────────────────────────────────────

    @filter.command("签到")
    async def checkin(self, event: AstrMessageEvent):
        """每日签到领纽粒。"""
        self._suppress_llm(event)
        async for r in self._do_checkin(event):
            yield r

    @filter.command("打卡")
    async def checkin_alias(self, event: AstrMessageEvent):
        """「打卡」是「签到」的别名。"""
        self._suppress_llm(event)
        async for r in self._do_checkin(event):
            yield r

    async def _do_checkin(self, event: AstrMessageEvent):
        self._suppress_llm(event)
        await self._remember_umo(event)

        # 群里不 @机器人 就签到会刷屏。默认要求 @，可通过配置放宽。
        if (
            self.group_at_required
            and event.get_group_id()
            and not event.is_at_or_wake_command
        ):
            return

        result = await self._call(
            "/checkin",
            {"platform": self._platform(event), "platformId": self._uid(event)},
        )
        if "_error" in result:
            yield event.plain_result(f"❌ 签到失败：{result['_error']}")
            return
        if not result.get("bound"):
            yield event.plain_result(
                "⚠️ 你还没有绑定账号\n"
                "\n"
                "请发送：/绑定 <你的注册邮箱>\n"
                "然后按提示发送 /确认 <验证码>"
            )
            return

        if result.get("alreadyCheckedIn"):
            msg = str(result.get("message") or "").strip()
            if msg:
                yield event.plain_result(f"☑️ {msg}")
            else:
                yield event.plain_result("☑️ 今日已签到，明天再来领取纽粒吧")
            return

        # 优先使用后端返回的群聊安全版 message（含获得纽粒、连签天数、里程碑待领提示，不含余额）。
        backend_msg = str(result.get("message") or "").strip()
        if backend_msg:
            yield event.plain_result(f"✅ {backend_msg}")
            return

        total = result.get("totalReward", 0)
        bonus = result.get("bonusReward", 0)
        unit = result.get("rewardUnit") or "纽粒"
        streak = result.get("streak")
        lines = [
            "✅ 签到成功",
            "",
            f"✨ 本次获得：+{total} {unit}",
        ]
        if bonus:
            lines.append(f"🎖 等级加成：+{bonus} {unit}")
        if streak:
            lines.append(f"🔥 连签：{streak} 天")
        new_rewards = result.get("newRewards") or []
        if new_rewards:
            milestone_total = sum(int(r.get("amount", 0) or 0) for r in new_rewards)
            if milestone_total > 0:
                lines.append(f"🎁 解锁 {milestone_total} {unit}里程碑奖励（请前往网站领取）")
        yield event.plain_result("\n".join(lines))

    # ── 命令：查询 ──────────────────────────────────────────────────────

    @filter.command("我的积分")
    async def profile(self, event: AstrMessageEvent):
        """查询通用积分与纽粒余额、临期提醒、会员等级与今日签到状态。"""
        self._suppress_llm(event)
        await self._remember_umo(event)

        result = await self._call(
            "/profile",
            {"platform": self._platform(event), "platformId": self._uid(event)},
        )
        if "_error" in result:
            yield event.plain_result(f"❌ 查询失败：{result['_error']}")
            return
        if not result.get("bound"):
            yield event.plain_result(
                "你还没有绑定账号。\n"
                "请发送：/绑定 <注册邮箱>，然后按提示发送 /确认 <验证码>"
            )
            return

        tier = result.get("tier") or {}
        general_balance = result.get("generalBalance")
        checkin_balance = result.get("checkinBalance")
        lines = [
            "📊 我的账户",
            "",
        ]
        if general_balance is not None and checkin_balance is not None:
            lines.append(f"💰 通用积分：{general_balance}")
            lines.append(f"✨ 纽粒：{checkin_balance}")
        else:
            lines.append(f"💰 可用积分：{result.get('balance', 0)}")

        expiring_soon = int(result.get("expiringSoonPoints") or 0)
        if expiring_soon > 0:
            expiry_label = self._format_shanghai_date(result.get("nextExpiresAt"))
            if expiry_label:
                lines.append(
                    f"⏳ 临期提醒：{expiring_soon} 纽粒即将过期（最早 {expiry_label} 到期）"
                )
            else:
                lines.append(f"⏳ 临期提醒：{expiring_soon} 纽粒即将过期，请及时使用")

        lines.append(f"🎖 会员等级：{tier.get('label') or '—'}")
        lines.append(f"📈 累计获得：{tier.get('lifetimeEarnedPoints', 0)}")
        to_next = tier.get("pointsToNextTier", 0)
        if tier.get("nextTier") and to_next:
            lines.append(f"⬆️ 距下一等级还差 {to_next} 分")
        lines.append(f"📅 今日签到：{'✅ 已签' if result.get('checkedInToday') else '⭕ 未签'}")

        frozen = result.get("frozenBalance", 0)
        if frozen:
            lines.append(f"🧊 冻结中：{frozen}")

        yield event.plain_result("\n".join(lines))

    # ── 命令：商品查询 ──────────────────────────────────────────────────

    @filter.command("搜索")
    async def search(self, event: AstrMessageEvent, keyword: str = ""):
        """搜索商品：/搜索 <关键词>（留空则显示最近上架）

        请求体携带 platform / platformId / conversationType，供后端判定商品
        视角（SPEC-CHAT-BOT-001 / BOT-1b）。三者都必须来自**真实消息事件**：
        platformId 取 event.get_sender_id()，会话类型取 event.is_private_chat()。
        绝不能让用户用命令参数指定它们——那等于允许冒充他人或伪称私聊。

        缺字段时后端一律按 guest 处理，因此这三个字段是「能拿到 member 覆盖」
        的前提，不是可选项。

        本命令不做翻页：后端接口只接收 keyword / page，不接收 cursor。
        结果超出 8 条时提示加关键词缩小范围——这是有意设计，不是缺失。
        """
        self._suppress_llm(event)

        identity = self._identity(event)
        result = await self._call(
            "/products/search",
            {"keyword": keyword or None, **identity},
        )
        if "_error" in result:
            yield event.plain_result(f"❌ 搜索失败：{result['_error']}")
            return

        items = result.get("items") or []
        if not items:
            # ⚠️ 不能说「平台没有商品」：未绑定用户的空结果里可能藏着
            # members_only 商品，而它的数量与名称都不能透露。只说「没有可
            # 公开展示的」，并给出绑定路径。
            if keyword:
                head_line = f"🔍 没有找到「{keyword}」相关的可公开展示商品"
            else:
                head_line = "🔍 当前没有可公开展示的商品"
            # ⚠️ 文案必须是条件式。私聊下出现 guest 结果只有两种可能：
            # 未绑定，或已绑定但账号状态非「正常」（封禁/停用）。
            # 直接断言「绑定账号后可查看」会让已封禁的用户反复去绑定，
            # 而他已经绑过了——他需要的是知道账号状态有问题。
            if identity.get("conversationType") == "private":
                yield event.plain_result(
                    f"{head_line}\n"
                    "如尚未绑定，绑定后可查看登录用户专属商品；"
                    "已绑定的请确认账号状态正常。\n"
                    "绑定方式：/绑定 <注册邮箱>，然后按提示 /确认 <验证码>"
                )
            else:
                yield event.plain_result(
                    f"{head_line}\n"
                    "私聊机器人可查看更完整的结果（已绑定的账号直接可用）。"
                )
            return

        head = f"🔍 「{keyword}」找到 {len(items)} 个商品" if keyword else "🔥 最近上架"
        lines = [head, ""]
        for idx, item in enumerate(items[:8], start=1):
            # 用序号而非商品 id：用户在群里记不住长数字，回复序号即可查详情。
            mark = "🚫" if item.get("soldOut") else "📦"
            lines.append(f"{mark} {idx}. {item.get('name')}")
            lines.append(f"     💰 {item.get('price')} 积分 ｜ 库存 {item.get('stockLabel')}")
        lines.append("")
        lines.append("发「商品 <序号>」查看详情")
        if result.get("hasMore"):
            lines.append("（还有更多结果，可加关键词缩小范围）")
        # 群聊里的结果一律是 guest 视角（后端对 group 不授予 member），
        # 因此这里引导到私聊是诚实的，不是营销话术。
        if identity.get("conversationType") == "group":
            lines.append("💬 私聊机器人可查看更多商品（需绑定）")

        # 缓存本次结果，供 /商品 <序号> 使用
        await self._cache_search_result(event, [i.get("id") for i in items[:8]])
        yield event.plain_result("\n".join(lines))

    @filter.command("商品")
    async def product_detail(self, event: AstrMessageEvent, target: str = ""):
        """查看商品详情：/商品 <序号> 或 /商品 <商品ID>"""
        self._suppress_llm(event)

        if not target:
            yield event.plain_result(
                "用法：商品 <序号>\n"
                "先发「搜索 <关键词>」拿到序号，再发「商品 1」查看详情。"
            )
            return

        product_id = await self._resolve_product_target(event, target)
        if product_id is None:
            yield event.plain_result(
                f"❌ 无法识别「{target}」\n"
                "请先发「搜索 <关键词>」，再用列表里的序号查询。"
            )
            return

        result = await self._call(
            "/products/detail",
            {"productId": product_id, **self._identity(event)},
        )
        if "_error" in result:
            yield event.plain_result(f"❌ 查询失败：{result['_error']}")
            return
        # 商品存在但仅登录可见：后端返回 200 { found: false, loginRequired: true }，
        # 且**不含任何商品字段**。这里只提示去绑定，不能假装商品不存在，
        # 也不能凭序号猜出商品名（序号来自 guest 搜索结果，群成员可见）。
        if result.get("loginRequired"):
            yield event.plain_result(
                "🔒 该商品需登录查看，请绑定账号后私聊机器人查询。\n"
                "绑定方式：/绑定 <注册邮箱>，然后按提示 /确认 <验证码>"
            )
            return
        if not result.get("found"):
            yield event.plain_result(
                "❌ 该商品不存在或已下架\n"
                "发「搜索 <关键词>」看看还有什么。"
            )
            return

        p = result.get("product") or {}
        lines = [
            f"📦 {p.get('name')}",
            "",
            f"💰 价格：{p.get('price')} 积分",
            f"📊 库存：{p.get('stockLabel')}",
        ]
        if p.get("merchantName"):
            lines.append(f"🏪 商家：{p['merchantName']}")
        if p.get("categoryLabel"):
            lines.append(f"🏷 分类：{p['categoryLabel']}")
        if p.get("ratingAvg"):
            lines.append(f"⭐ 评分：{p['ratingAvg']}")
        if p.get("soldOut"):
            lines.append("")
            lines.append("🚫 该商品目前已被抢光")

        # 商品描述可能很长，截断避免刷屏。
        desc = (p.get("description") or "").strip()
        if desc:
            snippet = desc if len(desc) <= 120 else desc[:120] + "…"
            lines.append("")
            lines.append(snippet)

        lines.append("")
        lines.append(f"🔗 {p.get('url')}")
        lines.append("（下单请到网站完成）")
        yield event.plain_result("\n".join(lines))

    async def _cache_search_result(self, event: AstrMessageEvent, ids: list):
        """缓存最近一次搜索结果，让 /商品 <序号> 能映射回商品 id。

        用 KV 存储而非内存：AstrBot 热重载插件会清空进程内状态，而用户
        很可能先搜索、过一会儿再点详情。
        """
        try:
            await self.put_kv_data(
                f"search:{self._uid(event)}", [int(i) for i in ids if i]
            )
        except Exception as exc:  # noqa: BLE001 - 缓存失败不影响搜索本身
            logger.debug(f"[MoNexus] 缓存搜索结果失败: {exc}")

    async def _resolve_product_target(self, event: AstrMessageEvent, target: str):
        """把用户输入的「序号」或「商品ID」解析成商品 id。

        序号优先，因为搜索结果里的 1..8 是用户唯一看到的数字。若序号越界
        或没有搜索缓存，则把输入当作商品 ID 直接查询——商品对访客公开，
        没必要限制只能查搜索结果内的项。
        """
        raw = str(target).strip()
        if not raw.isdigit():
            return None
        value = int(raw)
        if value < 1:
            return None

        cached = None
        try:
            cached = await self.get_kv_data(f"search:{self._uid(event)}", None)
        except Exception:  # noqa: BLE001 - 缓存不可用不影响按 ID 查询
            cached = None

        if isinstance(cached, list) and 1 <= value <= len(cached):
            return cached[value - 1]

        return value

    # ── 定时催签 ────────────────────────────────────────────────────────

    async def _remind_unchecked(self):
        """拉取今日未签到的已绑定用户，逐个私聊提醒。"""
        result = await self._call("/unchecked", {"platform": self.platform_override or "qq"})
        if "_error" in result:
            logger.warning(f"[MoNexus] 催签名单拉取失败：{result['_error']}")
            return

        users = result.get("users", [])
        if not users:
            logger.info("[MoNexus] 今日全员已签到，无需催签。")
            return

        sent = 0
        for u in users:
            platform_id = str(u.get("platformId") or "")
            if not platform_id:
                continue

            umo = await self._umo_for(platform_id)
            if not umo:
                # 该用户绑定后从未私聊过机器人，无从得知其 UMO（platform_id
                # 由用户在 AstrBot 配置里指定，无法推断）。跳过并记录。
                logger.debug(f"[MoNexus] 用户 {platform_id} 无 UMO 记录，跳过催签")
                continue

            try:
                await self.context.send_message(
                    umo, MessageChain().message(self.reminder_message)
                )
                sent += 1
                # 逐个限速：平台对主动私聊有风控，太快会被限制。
                await asyncio.sleep(1.5)
            except Exception as exc:  # noqa: BLE001 - 单人失败不应中断整批
                logger.debug(f"[MoNexus] 私聊 {platform_id} 失败: {exc}")

        logger.info(f"[MoNexus] 催签完成：{sent}/{len(users)} 条已发送")
