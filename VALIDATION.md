# 交付验证记录

日期：2026-12-05；环境：本机 Docker Desktop Linux daemon 29.4.2，linux/amd64。未访问、修改或部署用户现有服务器。

以下原始测量与 79 项测试是初版 `2026.12.05` 的历史记录；后续 4.10.3.0 兼容更新与唯一管理员支持记录见文末。

## 已执行

| 检查 | 实际结果 | 范围 |
|---|---|---|
| 默认自动化测试 | **79 passed, 9 skipped** | 78 个单元/ASGI/安全用例 + 1 个真实本地 HTTP Range/302 传输用例；9 个需专用 Emby 的用例默认跳过 |
| 真实隔离 Emby 集成测试 | **9 passed** | 官方镜像 Emby 4.9.1.80；真实登录、普通用户、权限、Sessions、Items、PlaybackInfo、撤销；OpenList/CDN 仅合成响应 |
| 原文件 GET/HEAD | 通过 | 授权后 302、空正文、no-store；失败无 Location；HEAD 失败无正文 |
| 原 sign 不参与取链 | 通过 | 合成 STRM `sign=EXPIRED`；API 收到的是解码后的纯文件路径；服务未请求旧 URL |
| 真实客户端 302 后 Range | 通过，限定本地合成源 | 独立 HTTP 服务实际返回 206；httpx 客户端跟随 302，保留 Range，验证 0 与 65536 两处各 4 字节及 Content-Range，确认原 Token 查询未出现在源站请求。此单项测试注入 localhost HTTP URL，仅为传输夹具，不修改生产 HTTPS/公网限制 |
| Nginx 片段 | `nginx -t` 成功 | 独立 nginx:stable-alpine 容器，测试配置包含交付片段；没有 reload 用户 Nginx |
| Compose | `config --no-env-resolution --quiet` 成功 | 使用 .env.example 校验结构，不含真实密钥 |
| 生产镜像构建 | 成功 | 固定 Python 基础镜像 digest 和完整生产依赖锁 |
| 缺少必填配置 | 启动失败，exit 1 | 只输出固定中文提示与框架启动堆栈，不输出配置值 |
| 安全运行选项 | 通过 | UID/GID 10001、read_only=true、cap_drop ALL、no-new-privileges、128 MiB、init、只绑定宿主机 127.0.0.1 |
| 健康检查 | HTTP 200 / healthy | `/healthz` 不访问外部服务；签发开关关闭也正常返回存活 |
| SIGTERM 正常关闭 | 完成 | 日志确认 `Application shutdown complete`；无超时强杀。此固定 Uvicorn 版本结束后回传 SIGTERM，容器 exit 143，不误报为 exit 0 |

真实鉴权测试证明的关键差异：

- 不可见媒体：同一 Token 的 `/Items?Ids=...&Recursive=true` 返回空 Items；PlaybackInfo 却能返回该媒体源。因此代码必须保留独立资源查询。
- 禁止播放：用户可见媒体、PlaybackInfo 仍可能有源；本服务读取明确的 EnableMediaPlayback=false 后拒绝，不向 OpenList 请求。
- 跨用户遥控：可以看见其他用户 Sessions；代码不能按客户端 DeviceId 过滤后认定身份，必须拒绝歧义、管理员及跨用户遥控。
- 相同 Token 在第一次请求成功后，经真实 `POST /Sessions/Logout` 撤销，下一次代理请求立即被拒绝，OpenList 调用次数没有增加。
- 真实 STRM：item.Path 是本地 `.strm`；MediaSources[].Path 为其远程 URL。可选本地映射分支另有 Linux 文件和符号链接测试。

## 实际资源测量

最终生产镜像：`emby-openlist-redirect:local`

```text
Image ID:
sha256:e3d907b4701a61070da57088da7bcbe9cc0ef4f8849810b2d1dbdc077670cb4b

docker image inspect .Size: 49,208,479 bytes
Docker Desktop image ls CONTENT SIZE: 49.2 MB
Docker Desktop image ls DISK USAGE:   203 MB

最终非 root / 只读 / init 容器启动后、健康检查后的 docker stats:
38.71 MiB / 128 MiB，2 PIDs
```

CONTENT SIZE 和 DISK USAGE 是此 Docker Desktop/containerd 的不同统计口径；不能把 49.2 MB 说成部署所需的完整磁盘空间。内存只是一次空闲样本，不能代表高并发峰值、长期稳定值或所有 Linux 宿主机。早期容器样本约 56 MiB，配置和内核记账会影响数值。没有编造峰值吞吐或长期压测结果。

复测命令：

```bash
docker image ls emby-openlist-redirect:local
docker image inspect emby-openlist-redirect:local --format '{{.Size}}'
docker stats --no-stream
docker compose exec redirect id
```

测试依赖出现两条上游 DeprecationWarning：FastAPI telemetry 的 OpenTelemetry logs API，以及 Starlette TestClient 对 httpx 的兼容提示。测试通过，没有隐藏这些警告；生产依赖和测试依赖均已完整锁定。未将迁移到其他客户端包作为额外未验证变更。

## 未完成，不能宣称通过

- 用户实际 Emby 版本、定制版/插件、所有账户和全局网络访问策略；目前只列出实测 4.9.1.80，其他版本拒绝。
- 实际 OpenList 实例、实际 QuarkTV 挂载与当前 raw_url；未使用用户 OpenList/夸克凭证。
- 实际 Cookie/Referer/UA/IP 绑定条件、直链有效期，以及驱动更新后的兼容性。
- Quark/CDN 的真实 TLS/CORS、真实 Range、长时间播放、实际客户端拖动及过期后的恢复。
- 用户 Nginx 的已有 location 顺序、^~、安全规则、HTTPS/WebSocket/登录/海报/进度和流量观测。
- 实际过期 Token：已验证无效 Token 和原生 Token 撤销；错误状态分支覆盖过期响应，但没有构造某种额外认证插件的过期 Token。
- 多架构构建、持续压力测试和长时间内存稳定性。

README 提供真实环境验收步骤与单字节 Range 工具。默认 `EMBY_AUTH_VERIFIED_VERSION` 为空、`OPENLIST_DIRECT_VERIFIED=false`，这些未验证情况不会默认放行。302 只说明限定检查成功并签发地址，不是完整播放验收。

测试容器在初始交付前停止并清理；本地构建镜像保留，方便审查和复测。初始验证阶段没有上传镜像仓库，后续按用户要求完成下述发布。

## 后续公开发布

2026-12-05 已将完整项目上传到 `SuchLovelyU/emby-openlist-proxy`，保留仓库原有 MIT LICENSE。生产镜像直接使用上述通过验证的本地构建结果，没有重新构建或修改应用源码。

初次发布时，Docker Hub 的 `suchlovelyu/emby-openlist-proxy:2026.12.05` 和 `:latest` 均已上传，并通过公开 API 核对为 active、仓库公开可见。当时两个标签的摘要均为：

```text
sha256:e3d907b4701a61070da57088da7bcbe9cc0ef4f8849810b2d1dbdc077670cb4b
```

原生运行平台为 linux/amd64；索引中的 unknown/unknown 条目是构建证明，不代表另一个可运行架构。仓库新增 `docker-compose.image.yml`，可直接拉取镜像，不需要在服务器构建。兼容范围、验收开关和未完成的用户真实环境验证均未改变。

## Emby 4.10.3.0 兼容更新：2026.12.05-2

用户反馈版本拒绝后，先使用官方 `emby/embyserver:4.10.3.0` 镜像在本机隔离 tmpfs 配置中验证，未修改远程服务器。官方测试镜像摘要：

```text
sha256:b5c1a00316672f54d91fbc96b8e5376d6a06590ddf728fcb7dd59976bbf8bab5
```

候选审计通过后才将 4.10.3.0 加入生产允许列表，并移除候选测试的临时版本设置。正式源码再次运行：

- 默认测试：**82 passed, 9 skipped**；新增两种已验收版本匹配，以及未知版本仍拒绝的回归。
- 真实隔离 Emby 4.10.3.0：**9 passed**；不替换生产版本守卫。
- 真实隔离 Emby 4.9.1.80：**9 passed**；确认原版本兼容性保持。

真实测试包含 GET/HEAD 成功、不可见媒体拒绝、可见但禁播拒绝、遥控/伪造 DeviceId 拒绝、无凭证/无效 Token、错误 MediaSourceId、撤销后下一次请求拒绝。两种版本中 PlaybackInfo 仍不能独立作为授权证明，所以独立资源查询与全部策略检查均保留。

本次只更新已验证版本集合和测试夹具的版本选择能力，没有关闭版本守卫、授权判断或 OpenList 直链验收。未知版本仍拒绝，配置必须与 Emby 实际版本完全一致。

新生产镜像已构建，内容大小为 49,208,495 bytes，原生架构 linux/amd64。镜像中的应用源码哈希与本次回归代码一致；发布摘要为：

```text
sha256:e2d95d2daf164de87390e507311ff73309c5b8cd67d395dcd48163350649680f
```

初版的空闲内存样本不作为新版的重新测量结果。新版本固定标签为 `2026.12.05-2`，`latest` 指向同一新摘要；原 `2026.12.05` 标签保持原摘要。

仅对用户提供的公开版本接口进行了只读查询，未登录或修改远程服务器；实际 Quark/CDN、远程账号策略和客户端拖动依然需要用户验收。初版固定标签 `2026.12.05` 不覆盖；新版使用 `2026.12.05-2` 和更新后的 `latest`。

## 唯一管理员身份确认与播放支持：2026.12.05-3

移除按管理员角色一刀切拒绝的行为。使用请求者 Token 调用 Emby 的管理员专用 Auth/Keys 接口，以完整服务 Key 列表排除服务凭证，再通过同一 Token 的完整 Users/Query 结果确定唯一管理员。所有播放、资源、媒体源检查仍执行；多个管理员、列表截断或无法证明身份时默认拒绝。普通用户保持原有保守的会话识别边界。

生产代码不使用客户端指定 UserId 来选择管理员，不创建身份探测会话，不配置额外服务密钥。鉴权结果不缓存。管理员自身禁播/禁止远程访问仍被拒绝；服务 API Key 不能冒充已登录管理员。两类身份列表均限定 256 条且要求总数与响应一致。

正式源码验证：

- 默认测试：**100 passed, 22 skipped**，包括角色变化、列表不完整、未知模型、服务 Key 拒绝，以及内部管理接口不对外暴露。
- Emby 4.9.1.80：**22 passed**，真实鉴权回归。
- Emby 4.10.3.0：**22 passed**，真实鉴权回归。

实际覆盖管理员与普通用户 GET/HEAD、管理员在其他普通用户在线时播放、管理员禁播且伪造 UserId 仍拒绝、管理员撤销 Token 后立即拒绝、普通用户越权、错误媒体源、服务 API Key 冒充、第二个管理员（含隐藏/禁用）导致身份不明时拒绝。OpenList/CDN 仍为合成响应，不声称用户真实影片已经播放成功。

额外检查服务 Key 的原始、全大写和 GUID 连字符表示，三种形式均不能取得直链，防止凭证表示差异成为绕过路径。

早期验证发现会话的客户端标记可被另一个用户更新，因此没有把“加随机会话标记后查 Sessions”作为管理员身份凭据。当前可靠绑定范围明确限于唯一管理员账户，多管理员不在已支持范围。临时测试账号、会话及服务 Key 仅存在于本地可丢弃 Emby 夹具，未修改用户远程服务。

新生产镜像内容大小 49,209,293 bytes，平台 linux/amd64。镜像中的应用源码 SHA-256 与回归代码一致；`2026.12.05-3` 和更新后的 `latest` 使用同一摘要：

```text
sha256:a7b54af2c7152052c32dda0e59691040141434c49ee9a7f00dfa9b33c3051d4e
```

旧固定标签不覆盖；本次未重新测量空闲内存，不能把初版样本当作新版本测量。
