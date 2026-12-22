# 旅游知识库 · 管理端登录与数据隔离 SPEC（后续扩展）

> 版本：v1.0（2026-12-22 扩展开发）
> 所属扩展：管理端登录 + 两级角色 + 租户隔离（在模块 1/2/8 基础上新增；不新增页面、不改知识治理状态枚举）
> 依据：`1_PRD/旅游知识库PRD.md` 9.1/6.2、`3_概要设计/数据实体设计.md` 5.8/5.9、`3_概要设计/旅游知识库概要设计总纲.md` 7.4/8.4、`5_各个模块的文档/1_资料管理/…-SPEC.md`、`2_知识单元管理/…-SPEC.md`、`4_智能问答与引用来源/…-SPEC.md` v1.3、`8_契约与基础设施/…-SPEC.md`

## 0. 文档说明

### 0.1 目标

把现有 `tenant/acl` 占位字段用起来：新增管理端登录、两级角色与租户数据范围隔离，同时**不破坏用户端匿名问答**。

- 管理端接口（`/api/materials*`、`/api/units*`）必须登录；未登录返回 HTTP 401 统一错误响应。
- 两级角色：`super_admin`（看全部租户、可创建用户）/ `admin`（只看自己 `tenant_id` 的资料和知识单元）。
- 账号由管理员命令行创建（`rag/main.py create-user`），不硬编码默认密码，不做自助注册、不做完整 RBAC 菜单权限、不做发布审核流、不做用户管理页面。
- 用户端 `/api/qa/ask` 保持匿名可用；已登录时 `Query.acl` 取当前用户 `acl_json`（未登录回退 `["public"]`），`Query.user_id` 仍为 `anonymous`。

### 0.2 硬规则

- 不改知识治理状态枚举（`publish_status` / `parse_status` / `import_job.status`），不改发布/下架/重传规则。
- 不引入新第三方依赖：密码用标准库 `hashlib.pbkdf2_hmac('sha256')` + 随机盐；会话用 SQLite 表 + HttpOnly Cookie；token 只存哈希。
- 所有代码中文 docstring 与关键逻辑中文注释；既有单测继续通过（受影响用例补登录辅助），新增权限测试。
- 错误码：未登录用 HTTP 状态同值 `401`（`{code:401, message, data:null}`，不写入封闭的 `ERROR_TABLE`）；参数校验沿用 `1001`；跨租户按“对象不存在”沿用 `2004`（资料）/`3001`（知识单元）。

### 0.3 数据表（在 `biz_repo.init_schema` 以 `CREATE TABLE IF NOT EXISTS` 新增，兼容已有 `data/app.db`）

| 表 | 字段 | 说明 |
| --- | --- | --- |
| `app_user` | `id` PK、`username` UNIQUE、`password_hash`、`salt`、`role`、`tenant_id`、`acl_json`、`status`、`created_at` | 管理端账号；角色仅 `super_admin` / `admin`；`acl_json` 默认 `["public"]`；`status` 默认 `active`（`disabled` 停用） |
| `user_session` | `token_hash` PK、`user_id`、`created_at`、`expires_at` | 管理端会话；`token_hash = sha256(token)`；默认 7 天过期 |

- 现有资料/知识单元的 `tenant/acl` 保持原值，不做额外迁移；`TravelMaterial` 上传时写入当前用户 `tenant_id`，`created_by/updated_by` 改为当前用户名。

### 0.4 接口清单

| 接口 | 方法 | 鉴权 | 说明 |
| --- | --- | --- | --- |
| `/api/auth/login` | POST | 公开 | JSON `{username, password}`；成功 HTTP 200 + `Set-Cookie: tk_session=...; HttpOnly; SameSite=Lax; Max-Age=604800; Path=/`；失败 401；缺参数 1001 |
| `/api/auth/logout` | POST | 可选 | 删除当前会话并清除 Cookie（未登录也返回成功，幂等） |
| `/api/auth/me` | GET | 必须登录 | 返回 `{user: {id, username, role, tenant_id, acl, status}}`（不含 `password_hash/salt`）；未登录 401 |
| `/api/materials` 及子路径 | GET/POST | 必须登录 | 列表按 `tenant_id` 过滤（total 同口径）；详情/重传跨租户 404（2004）；上传写入当前用户租户与用户名 |
| `/api/units` 及子路径 | GET/POST | 必须登录 | 列表按来源资料所属 `tenant_id` 过滤（total 同口径）；详情/发布/下架跨租户 404（3001）；下架 `updated_by`=当前用户名 |
| `/api/qa/ask` | POST | 公开 | 保持匿名可用；已登录时 `Query.acl = acl_json`，未登录 `["public"]`；`user_id` 始终 `anonymous` |
| `/api/health`、`/api/meta/categories` | GET | 公开 | `index.html` 匿名调用分类接口，保持公开 |

- 鉴权依赖：`routes_auth.get_current_user` / `routes_auth.require_admin`（从 Cookie 取 token → sha256 → 查 `user_session` → 校验过期 → 查 `app_user` → `status=active` → 角色合法）。
- 会话 Cookie：`tk_session`（可配 `auth.cookie_name`）、`HttpOnly`、`SameSite=Lax`、`Max-Age=604800`（可配 `auth.session_ttl_seconds`）、`Path=/`、`Secure` 默认 False（可配 `auth.cookie_secure`）。

### 0.5 配置项（`rag/infra/config.py`；`config/.env.example` 与 `config/config.example.yaml` 增加模板）

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `auth.cookie_name` | `tk_session` | 会话 Cookie 名 |
| `auth.session_ttl_seconds` | `604800` | 会话有效期（秒，7 天） |
| `auth.cookie_secure` | `false` | Cookie 是否仅 HTTPS（本地 HTTP 默认 False） |

### 0.6 前端（`rag/static/admin.html`）

- 未登录显示登录表单；登录成功进入原管理界面；页头显示用户名、角色（超级管理员/管理员）与退出按钮；接口返回 401 时切回登录态。
- 不新增用户管理页面；不改 `index.html` 与 `qa.html`（匿名问答不变）。

### 0.7 账号创建命令

```bash
python -m rag.main create-user --username admin --password <自设密码> --role admin --tenant default --acl public
python -m rag.main create-user --username super --password <自设密码> --role super_admin --tenant default --acl public
```

- 默认 `role=admin`、`tenant=default`、`acl=public`；缺 `--username`/`--password`、非法角色返回非 0；用户名重复返回非 0；输出不打印密码与哈希。

### 0.8 测试

- `tests/test_auth.py`：密码哈希（PBKDF2 + 随机盐、校验）、会话 token 只存 sha256、角色仅两种、表创建幂等、create-user 子命令、`public_user` 过滤敏感字段。
- `tests/test_routes_auth.py`：登录成功/Cookie 属性、密码错误、缺参数、停用账号、登出、未登录 401、会话过期/伪造 token、管理端全部接口未登录 401、admin 跨租户列表/详情/重传/发布/下架（404 或过滤）、super_admin 放行、写操作 `created_by/updated_by`、`/api/qa/ask` 匿名可用与已登录 acl、公开接口保持公开。
- 回归：既有测试受影响的夹具补登录辅助（默认创建 super_admin 并登录），全部 `pytest` 通过。
