# astrbot_plugin_monexus_checkin

MoNexus 平台 QQ / IM 签到与账号查询插件（AstrBot v4+），对应后端 `SPEC-CHAT-BOT-001` 机器人接口。

当前版本：`1.3.0`（已对齐双余额与「纽粒 NexuDot」口径）。

## 功能一览

- **账号绑定 / 解绑**：`/绑定 <注册邮箱>` → `/确认 <6位验证码>`，全程在聊天内完成，支持 `/解绑`。
- **每日签到（领纽粒）**：`签到` / `打卡`（群聊默认需 `@机器人`）。
  - 优先展示后端 `/api/bot/checkin` 返回的**群聊安全版 `message`**（包含获得纽粒、会员等级加成、连签天数与里程碑待领提示，**不包含账户余额**）。
  - 重复签到优先使用后端 `message` 提示。
- **双余额与等级查询**：`我的积分`。
  - 分开展示 **通用积分**（`generalBalance`）与 **纽粒**（`checkinBalance`）。
  - 当 `expiringSoonPoints > 0` 时展示临期提醒与最早到期日（`nextExpiresAt`，按北京时间 `Asia/Shanghai` 格式化）。
  - 同时展示会员等级、累计获得、升级差距、今日签到状态与冻结余额（如有）。
- **商品发现（只读）**：`搜索 [关键词]`、`商品 <序号|ID>`（私聊已绑定账号走 `member` 视角，群聊走 `guest` 视角）。
- **定时催签**：按配置时间（默认每日 21:00）拉取今日未签到的已绑定用户，仅向曾私聊记录过 UMO 的用户发送私聊提醒。
- **配置自检（管理员）**：`/检查配置`（发送只读未绑定探针验证后端连通性与 HMAC 签名）。

## 命令列表

| 命令 | 说明 | 权限 / 场景 |
|---|---|---|
| `/绑定 <注册邮箱>` | 向注册邮箱发送 6 位绑定验证码 | 所有用户 |
| `/确认 <验证码>` | 完成 IM 账号与 MoNexus 站内账号绑定 | 所有用户 |
| `/解绑` | 解除当前 IM 账号绑定 | 所有用户 |
| `签到` / `打卡` | 每日签到领取纽粒（群聊安全回复，不含余额） | 群聊默认需 `@机器人` |
| `我的积分` | 查看通用积分、纽粒、临期提醒、等级与今日签到状态 | 所有用户 |
| `搜索 [关键词]` | 搜索平台商品（最多返回 8 条） | 群聊仅公开商品；私聊支持登录可见 |
| `商品 <序号\|ID>` | 查看商品详情与下单链接 | 同上 |
| `/检查配置` | 校验 `api_base`、`bot_secret` 与后端通道 | AstrBot 管理员 |

## 配置项（`_conf_schema.json`）

在 AstrBot 插件配置面板填写（运行期配置保存于 AstrBot `data/config/astrbot_plugin_monexus_checkin_config.json`，**切勿将运行配置与密钥提交至仓库**）：

| 字段 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `api_base` | string | `""` | MoNexus 后端根地址（不带 `/api`，如 `https://your-domain.com`） |
| `bot_secret` | string (secret) | `""` | 与 MoNexus 后端 `BOT_SHARED_SECRET` 一致的共享密钥 |
| `platform` | string | `""` | 平台兜底标识；留空自动按适配器归一化（如 `aiocqhttp → qq`） |
| `group_at_required` | bool | `true` | 群聊签到是否必须 `@机器人` |
| `reminder_enabled` | bool | `true` | 是否启用每日定时催签 |
| `reminder_hour` | int | `21` | 催签小时（24 小时制） |
| `reminder_minute` | int | `0` | 催签分钟 |
| `reminder_message` | string | `今天还没签到哦，回复「签到」即可领取纽粒～` | 催签私聊默认文案 |

## 与 MoNexus 后端接口关系

所有请求统一走 `POST {api_base}/api/bot/*`，使用 `HMAC-SHA256` 签名（参与签名字段为请求体全部非空字段 + `timestamp` + `_path`，按 key 字典序拼接 `k=v`，头部携带 `X-Bot-Sign` 与 `X-Bot-Timestamp`，容差 ±5 分钟，绝不携带 `userId`）：

| 后端路径 | 对应命令 / 能力 | 关键消费字段 |
|---|---|---|
| `POST /api/bot/bind/request` | `/绑定` | `platform`, `platformId`, `email` |
| `POST /api/bot/bind/confirm` | `/确认` | `nickname`, `userId` |
| `POST /api/bot/unbind` | `/解绑` | `unbound` |
| `POST /api/bot/checkin` | `签到` / `打卡` | `bound`, `alreadyCheckedIn`, `message`, `totalReward`, `bonusReward`, `rewardUnit`, `streak`, `newRewards` |
| `POST /api/bot/profile` | `我的积分` / `/检查配置` | `bound`, `balance`, `generalBalance`, `checkinBalance`, `expiringSoonPoints`, `nextExpiresAt`, `frozenBalance`, `checkedInToday`, `tier` |
| `POST /api/bot/unchecked` | 定时催签 | `users[].platformId` |
| `POST /api/bot/products/search` | `搜索` | `items`, `hasMore` |
| `POST /api/bot/products/detail` | `商品` | `found`, `loginRequired`, `product` |

## 部署与升级方式

1. **依赖**：`aiohttp>=3.9.0`（见 `requirements.txt`），要求 AstrBot `>=4.0.0`。
2. **安装 / 升级**：
   - 将本目录部署到 AstrBot 插件目录：`data/plugins/astrbot_plugin_monexus_checkin/`（升级前先在插件扫描目录**外部**备份旧版及配置，切勿将备份留在 `data/plugins/` 下）。
   - 保留 `data/` 与 AstrBot 持久化配置文件 `data/config/astrbot_plugin_monexus_checkin_config.json`。
   - 重载插件或重启 `astrbot` 容器（无需重启 NapCat）。
3. **验证**：
   - 管理员发送 `/检查配置` 确认后端连通与签名通过。
   - 群聊发送 `@机器人 签到` 确认返回纽粒且无余额露出；发送 `我的积分` 确认通用积分、纽粒与临期提醒正常展示。
