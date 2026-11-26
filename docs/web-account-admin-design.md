# 网页端账号管理 + 建会策略 · 设计方案

> 目标：把「登录/配置腾讯会议账号」和「建会策略」从命令行控制台搬进管理网页，做到**不用 SSH、不用 noVNC 也能完成登录**，并可按需关闭会议查询、直接尝试创建。
> 状态：**P0 已实现**（账号管理 / 登录任务 / 通讯录同步 / 容量配置已落地，待联调与 operator_id + IP 白名单）。
> **Oct 14 需求修订**：① 账号不再写死原 301–305，登录账号 / 查询账号 / userid 全部可配置；② 优先支持从企业通讯录接口自动拉取账号（已确认腾讯会议开放平台提供用户列表 API，见 §3.3）；③ 每个账号可配置开会容量（300/500 人），**仅配置了主持人密钥（host_key）的账号允许选 500 人，其余默认只能建 300 人会议**。

---

## 1. 现状与痛点

| 现状 | 问题 |
| --- | --- |
| 登录靠 `python create_via_web.py --login <uid>` | 要 SSH 进服务器/开控制台；`login_once` 是阻塞式的，结尾还 `input()` 等回车 |
| 扫码要盯着 noVNC 虚拟桌面（`6080`） | 额外端口、体验重、手机上没法操作 |
| 账号有两个真源 | 建会用 `.env` 的 `MEETING_ACCOUNTS`，登录用 `python/accounts.json`，改一处容易漏另一处 |
| 预检写死 REST 查询 | `PRECHECK_TIMEOUT` 只能调超时，无法关掉查询；REST 不可用时只能"降级尽力而为"，不能显式选择 |
| 账号与容量写死 | 原按 301–305 固定账号，无法随企业账号变动自动调整；300/500 人容量无法按账号区分 |

**直接后果**：账号登录态一掉，就必须上控制台，运维成本高——这正是当前「几个账号都登录不了」卡住的原因。

### 1.1 Oct 14 需求修正（相对初版）

1. **账号不写死原 301–305**：建会候选、登录账号、查询账号（operator_id）均可配置，不再硬编码。
2. **查询账号可换**：用于「企业通讯录同步」的 `operator_id` 可在网页配置，不一定是企业管理员，只要该 userid 有「查看企业通讯录」权限即可。
3. **登录账号 / userid 可配**：每个账号的 `userid`、`name`、`account` 全部在 `accounts.json` 与网页维护。
4. **优先自动发现**：能拉企业通讯录就自动列出候选账号，用户在网页勾选导入，不必手填（见 §3.3）。
5. **按账号配置开会容量 300/500**：仅带 `host_key` 的账号可建 500 人会议，其余强制 300 人。

**结论**：账号真源统一收敛到 `python/accounts.json`（`.env` 的 `MEETING_ACCOUNTS` 仅作回退），并新增「从企业通讯录同步」能力。

---

## 2. 总体架构

```
管理网页 admin.html（新增「会议账号」「建会策略」卡片）
        │  fetch + ADMIN_TOKEN
        ▼
Flask 后端 h5/app.py（新增 /api/admin/accounts/*、/api/admin/settings）
        │
        ├─ 登录任务管理器 LoginTaskManager（全局单飞锁 + 状态机 + 超时清理）
        │        └─ 后台线程：Playwright(persistent profile) → 截二维码 → 等登录 → save_state
        │
        ├─ 企业通讯录同步 tencent_meeting.list_corp_users(operator_id)（§3.3）
        │
        └─ 配置读写：python/accounts.json（账号真源，含容量/host_key）、h5/settings.json（策略）
```

核心思路：**登录是长任务，不能塞进一次 HTTP 请求**。改成「发起任务 → 拿 task_id → 前端轮询状态 → 后端异步推进」。

---

## 3. 数据模型

### 3.1 账号真源统一到 `python/accounts.json`

当前它只存登录凭证，升级为唯一真源（含建会用的显示名、开关、通讯录元数据、容量与主持人密钥）：

```json
{
  "accounts": [
    {
      "userid": "wemeeting8280568",
      "name": "302 备用号",
      "account": "138****8000",
      "password": "",
      "enabled": true,
      "order": 2,
      "uuid": "",
      "phone": "138****8000",
      "email": "",
      "source": "manual",
      "host_key": "",
      "capacity": 300
    }
  ]
}
```

- `name` 用于建会候选显示名与日志；`enabled=false` 的账号**不参与建会、不参与预检**。
- `uuid` / `phone` / `email`：来自企业通讯录自动发现时的补充字段（手动账号可留空，导入时按 userid 幂等合并）。
- `source`：`manual`（手填）或 `discovered`（通讯录同步自动发现后导入）。
- `host_key`：6 位**主持人密钥**（可选）。仅当该字段非空时，本账号才允许把 `capacity` 设为 `500`。
- `capacity`：开会容量，**取值 `300` 或 `500`，默认 `300`**。

**容量强规则（核心）**

- 只有配置了 `host_key`（非空）的账号，才能创建 500 人会议；UI 上「500」选项对无 host_key 的账号**置灰不可选**。
- 后端保存账号时做二次校验：若 `capacity == 500` 但 `host_key` 为空 → 拒绝保存并提示「需先填写主持人密钥」，或自动回落为 `300`。
- 建会候选筛选尊重容量：当某次建会需要 300 人以上规模时，仅有 `capacity==500 && host_key` 的账号进入候选池；普通会议从全部 `enabled` 账号中按 `order` 选取。
- 实际单场会议能否容纳 500 人，最终由该账号的腾讯会议套餐决定；若套餐不支持而强行传 500，腾讯侧会拒绝，后端将错误如实回传给前端，不静默吞掉。

- 兼容策略：`accounts.json` 存在时以其为准；不存在时回退 `.env` 的 `MEETING_ACCOUNTS`（保证不破坏现有部署）。
- `tencent_meeting.get_candidate_accounts()` 改为优先读 `accounts.json`，并利用已有的热加载能力（`_get_create_via_web` 按 mtime 重载）免重启生效。

### 3.2 策略配置 `h5/settings.json`

```json
{
  "precheck_source": "rest",
  "precheck_timeout": 10,
  "conflict_buffer_min": 30,
  "precheck_on_fail": "fallthrough",
  "account_discovery": "api",
  "discovery_operator_id": "",
  "discovery_auto_import": false
}
```

| 字段 | 取值 | 说明 |
| --- | --- | --- |
| `precheck_source` | `rest` / `web` / `off` | **用哪个接口查询会议**，或**不查询直接建** |
| `precheck_timeout` | 秒 | 预检总时限（现 `PRECHECK_TIMEOUT`） |
| `conflict_buffer_min` | 分钟 | 会议前后冲突缓冲 |
| `precheck_on_fail` | `fallthrough` / `abort` | 查询失败时：继续尽力建会 / 直接报错 |
| `account_discovery` | `api` / `off` | 是否开启「从企业通讯录同步账号」 |
| `discovery_operator_id` | userid 字符串 | 用于拉通讯录的账号（需有「查看企业通讯录」权限，可与建会账号不同） |
| `discovery_auto_import` | bool | 同步时是否自动接入状态正常的账号（false 则仅展示候选、手动勾选） |

**三种查询模式语义**

| 模式 | 行为 | 适用场景 |
| --- | --- | --- |
| `rest` | 调开放平台 `/v1/meetings` 查各账号已有会议，跳过冲突账号 | 默认；需 IP 白名单 |
| `web` | 用网页抓取会议列表（可选，P1 再做） | REST 未开白名单时 |
| `off` | **完全不查询**，按账号顺序直接尝试创建 | 最快；REST 不可用/要省配额时 |

`off` 模式下真实时段冲突由腾讯会议侧兜底（建会接口本身会拒绝），与现有「预检失败降级」行为一致，只是变成显式可控。

### 3.3 企业账号自动发现（从通讯录同步）

把「账号写死、手填麻烦」彻底解决：后端调用腾讯会议开放平台的用户列表接口，拉出企业内可登录账号，用户在网页勾选导入。

**可用接口（已确认存在）**

| 接口 | 翻页方式 | 特点 |
| --- | --- | --- |
| `GET /v1/users/list` | `page` + `page_size`(≤20) | 标准接口，推荐默认 |
| `GET /v1/corp/users` | `pos` + `next_pos` + `has_remaining` 游标；限频 10/100 每分钟 | 账户级全量 |
| `GET /v1/users/advance/list` | `size`(≤100)，支持 `status`/`department_id` 过滤 | 新版，可按状态/部门筛 |

**权限前置条件（唯一硬前提）**

1. 自建应用需开通「查看企业用户 / 管理企业用户」权限点；
2. 请求所用的 `operator_id`（`operator_id_type=1` 表示 userid）账号需有「查看企业通讯录」权限。

> ⚠️ 未开通上述权限时，接口会直接报权限错。此时 UI 自动降级为「手动新增账号」（见 §7），不阻塞其它功能。

**调用入库流程**

1. 后端 `tencent_meeting.list_corp_users(operator_id)` 复用现有 `_request`（TC3-HMAC-SHA256 签名）翻页拉全量；
2. `POST /api/admin/accounts/discover` → 返回**脱敏**候选列表（`userid`/`name`/`phone`，不含凭证）；
3. 网页「从企业通讯录同步」弹层展示候选，用户勾选要接入的账号；
4. `POST /api/admin/accounts/import` **幂等写入** `accounts.json`：已存在的 `userid` 只补 `uuid`/`phone`/`name` 与 `source="discovered"`，不覆盖既有 `password`/`host_key`/`capacity`/`enabled`；新账号按默认 `capacity=300`、`enabled=true` 写入；
5. 与「查询账号可换」衔接：候选账号池即 `accounts.json` 中 `enabled=true` 的账号，自动发现后候选池随通讯录变化而更新。

---

## 4. 后端 API 设计

所有接口沿用现有 `ADMIN_TOKEN` 校验与 CORS 设置。

### 4.1 账号

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/admin/accounts` | 账号列表（**密码脱敏**，只回 `has_password`；含 `capacity`/`has_host_key`） |
| POST | `/api/admin/accounts` | 新增或更新账号（保存时校验 `capacity==500 ⇒ host_key` 非空） |
| POST | `/api/admin/account/delete` | 删除账号（不删 profiles，保留登录态） |
| POST | `/api/admin/account/toggle` | 启用/停用 |

### 4.2 登录任务（核心新增）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/admin/accounts/login/start` | `{userid, mode:"qr"\|"password"}` → `{task_id}` |
| GET | `/api/admin/accounts/login/status` | `{task_id}` → `{status, qr, message, elapsed}` |
| POST | `/api/admin/accounts/login/cancel` | 取消任务并强制清理浏览器 |
| POST | `/api/admin/accounts/verify` | 走 `check_login`，返回是否真的已登录 |

`status` 状态机：`starting` → `waiting_qr` → `scanning` → `success` / `timeout` / `error` / `cancelled`

### 4.3 企业通讯录同步（§3.3）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/admin/accounts/discover` | 用 `settings.discovery_operator_id` 拉通讯录，返回脱敏候选 |
| POST | `/api/admin/accounts/import` | 幂等写入勾选的候选账号到 `accounts.json` |

### 4.4 策略

| 方法 | 路径 |
| --- | --- |
| GET/POST | `/api/admin/settings` |

---

## 5. 登录任务实现要点（关键）

这是本方案的技术核心，必须处理干净，否则会重现历史故障。

1. **任务化改造**：把 `login_once` 拆成可异步驱动的形式，去掉结尾的 `input()` 阻塞；由后台线程持有 browser context，任务状态存内存字典。
2. **全局单飞**：同一时刻只允许 1 个登录任务（profile 锁 + 浏览器资源）。新请求直接拒绝并提示「已有登录进行中」。
3. **二维码获取（多档兜底）**：
   - 优先定位登录 `iframe` 内的 `canvas`/`img` → `element.screenshot()`；
   - 退化到「登录卡片区域」整块截图；
   - 再退化到**整页截图**并标记 `diagnostic`，让用户在网页上也能看到页面实际状态（登录页形态多变，这一档很重要）。
   - 截图转 base64 存入 task 状态，前端直接 `<img src="data:image/png;base64,...">`。
4. **无头优先 + 自动降级**：默认 `headless=True`；若连续 N 次截不到二维码，自动切 Xvfb headed（`DISPLAY=:99`）重试。
5. **二维码自动刷新**：腾讯二维码有有效期，检测到图像变化即更新，并给前端倒计时提示。
6. **成功判定复用现有可靠信号**：进入「预定会议表单且有主题输入框」才算成功（`_wait_logged_in`），**不能**用「预定会议」按钮判定。
7. **落盘**：成功后调 `save_state`，同时写入 `profiles/<uid>/` 与 `cookies/<uid>.json`（后者是回灌兜底，NAS 上必须挂卷）。
8. **防泄漏（历史大病）**：任务结束/超时/取消时，一律 `ctx.close()` + `_force_kill_browser_for_profile()` 强杀残留进程并清 `SingletonLock`；默认超时 180s。

---

## 6. 前端交互与 UI 规范

沿用 `admin.html` 现有设计语言，新增两张卡片 + 一个弹窗 + 容量配置。

**设计令牌**（与现有管理页一致）

| 令牌 | 值 | 用途 |
| --- | --- | --- |
| `--brand` | `#07c160` | 主色/主按钮/成功态 |
| `--bg` | `#f2f3f5` | 页面底 |
| `--card` | `#fff` | 卡片 |
| `--text` / `--muted` | `#1f1f1f` / `#888` | 正文/次要 |
| `--danger` | `#fa5151` | 危险操作 |
| `--line` | `#e7e7e7` | 分隔线 |
| 圆角 | 卡片 `12px`、控件 `9px`、徽章 `6px` | |
| 容器 | `max-width:560px` 移动优先 | |

**「会议账号」卡片**
- 顶部：标题 + 「+ 新增账号」+ 「从企业通讯录同步」按钮 + 汇总（`3 个已启用 · 2 个登录态有效`）
- 每行：`名称` + `userid` + 状态徽章（`已登录` 绿 / `未登录` 灰 / `已停用` 灰）+ 容量徽章（`300人` / `500人·含密钥`）+ 操作（`扫码登录` 主按钮、`重新登录`、`验证`、`启用/停用`）
- 操作后立即刷新状态；`验证` 走 `/verify`，结果用徽章与提示反馈

**账号编辑 / 新增表单**
- 字段：`名称`、`userid`、`account`、密码（可留空）、`order`、**主持人密钥（host_key，6 位可选）**、**开会容量（300 / 500 单选）**
- **容量联动**：未填 `host_key` 时，「500」单选**置灰并提示「需先填写主持人密钥」**；保存时后端再次强校验
- 「从企业通讯录同步」入口：点开弹层列出脱敏候选（userid/name/phone），勾选后「导入选中」→ 幂等写入

**「建会策略」卡片**
- 分段控件三选一：`REST 查询会议` / `网页查询` / `不查询·直接建`
- 选中项下方给出一句话说明该模式的后果
- 冲突缓冲、查询超时两个数字输入 + 「保存策略」
- 通讯录同步子区：`account_discovery` 开关、`discovery_operator_id` 输入框（即「查询账号」）、`discovery_auto_import` 开关

**扫码登录弹窗**
- 二维码居中（160–200px），下方状态文案 + 失效倒计时
- 底部「取消」+「用人工桌面」（兜底：打开 noVNC，需容器映射 6080）
- 轮询间隔 2s；拿到 `success` 自动关闭并刷新账号列表

---

## 7. 风险与兜底

| 风险 | 兜底 |
| --- | --- |
| 无头环境二维码渲染不出 / 腾讯风控 | 自动切 Xvfb headed；仍不行走「用人工桌面」noVNC（已有 `login.sh`） |
| 登录任务浏览器进程泄漏占 profile 锁 | 超时 + 取消 + 结束时三重清理，复用 `_force_kill_browser_for_profile` |
| 二维码形态变更导致选择器失效 | 三档截图兜底，最差返回整页截图让用户看到实况 |
| `accounts.json` 含明文密码 | 已 gitignore；API 返回一律脱敏，只回 `has_password` |
| NAS 上 noVNC 兜底需要 6080 | 仅兜底路径需要，主路径（二维码轮询）不需额外端口 |
| 改账号后未生效 | 复用热加载；保存后提示「已生效，无需重启」 |
| 自动发现接口报权限错 | **降级为手动新增**，并在页面提示「当前应用/账号无通讯录权限，请改为手动添加」 |
| 账号误配 500 但无 host_key | 保存时后端强校验，回落 300；前端同步置灰 500 选项 |
| 套餐实际不支持 500 却传 500 | 腾讯侧拒绝，后端如实回传错误，不静默吞掉 |

---

## 8. 实施分期

| 阶段 | 内容 | 价值 |
| --- | --- | --- |
| **P0** | 账号列表（读）+ 扫码登录任务 + `verify` + 策略开关（`rest`/`off`）+ **从企业通讯录同步账号（§3.3）** + **按账号配置容量 300/500（仅 host_key 可 500）** | 直接解决「账号登不了要上控制台」「账号写死难维护」「300/500 容量无法区分」三个痛点 |
| P1 | 账号增删改、启用停用、密码登录模式、`web` 查询模式 | 完整自助运维 |
| P2 | 登录态健康巡检、过期提醒、批量重新登录 | 长期稳定性 |

建议先做 P0：它最小但能立刻让你在网页上把 5 个账号重新登一遍，并按企业通讯录自动发现账号、按账号设置 500 人容量。

---

## 9. 验收标准

- [ ] 管理页能列出 5 个账号，正确显示登录状态与容量徽章
- [ ] 点「扫码登录」弹出二维码，手机扫码后**网页端显示成功**，无需接触控制台
- [ ] 「验证」能准确区分真登录与假登录（复用主题输入框判定）
- [ ] 登录成功后 `profiles/<uid>/` 与 `cookies/<uid>.json` 均有鉴权 cookie 落盘
- [ ] 登录任务超时/取消后无残留 Chromium 进程
- [ ] 策略切到「不查询·直接建」后，建会日志不再出现「冲突预检」段落，直接按账号顺序尝试
- [ ] 全部改动无需重启后端即生效（热加载）
- [ ] 「从企业通讯录同步」能拉出候选账号并勾选导入；已存在 userid 不重复新建、只补字段
- [ ] 未开通通讯录权限时，同步按钮置灰并提示降级为手动新增
- [ ] 账号未填 `host_key` 时，容量「500」选项置灰不可选；强行保存 500 被后端拒绝/回落 300
- [ ] 配置了 `host_key` 的账号可设为 500 人；普通账号仅 300 人，建会候选筛选尊重该容量
