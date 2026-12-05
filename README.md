# Emby + OpenList 原文件播放直链代理

Python / FastAPI / httpx 单容器服务。Nginx 仅将下面两种原文件请求交给本服务：

```text
/emby/videos/{id}/original.{ext}
/videos/{id}/original.{ext}
```

服务逐次检查 Emby 用户、资源和媒体源，解析 STRM 中允许的 OpenList `/d/` 地址，调用 `POST /api/fs/get`，返回不缓存的 302。服务不请求旧 `/d/` 链接、不下载或转发视频、不运行 ffmpeg、不扫描媒体库、不改写 STRM。登录、海报、PlaybackInfo、进度、转码、HLS、字幕继续走现有 Nginx → Emby。

**先阅读兼容范围：本版对隔离实测的 Emby 4.9.1.80 / 4.10.3.0 + 原生认证 + 普通用户或可可靠识别的唯一管理员 + QuarkTV 原文件直链提供有限支持。默认不开启直链签发；不是任意 Emby 版本和任意 OpenList 驱动的通用授权网关。** 未确认的版本、策略、来源一律失败；没有管理员密钥旁路，也不提供任意路径/URL 换链接口。构建、部署不需要修改源码。版本扩展需要新增真实鉴权验证，不能仅修改版本字符串绕过限制。

## 获取项目与预构建镜像

- 源码：[SuchLovelyU/emby-openlist-proxy](https://github.com/SuchLovelyU/emby-openlist-proxy)
- Docker Hub：[suchlovelyu/emby-openlist-proxy](https://hub.docker.com/r/suchlovelyu/emby-openlist-proxy)
- 当前固定标签：`2026.12.05-3`；滚动标签：`latest`。初版 `2026.12.05` 只支持 Emby 4.9.1.80；`2026.12.05-2` 增加 4.10.3.0，但仍拒绝管理员。旧标签保留用于回滚。
- 预构建镜像为 `linux/amd64`，与本项目已验证的本地生产镜像内容一致。其他架构的预构建镜像尚未发布。

不需要在服务器构建镜像时，使用独立的 [docker-compose.image.yml](docker-compose.image.yml)：

```bash
git clone https://github.com/SuchLovelyU/emby-openlist-proxy.git
cd emby-openlist-proxy
cp .env.example .env
chmod 600 .env
# 编辑 .env，填写真实服务地址、OpenList Token 和允许的 origin；阅读后文兼容范围及验收步骤。
docker compose -f docker-compose.image.yml pull
docker compose -f docker-compose.image.yml up -d
```

`IMAGE_TAG` 环境变量默认 `2026.12.05-3`，可设为 `latest`；它只用于预构建镜像版 Compose。签发开关仍默认关闭，不因使用公开镜像而跳过权限或直链验收。使用该文件后，查看日志、停止、更新等命令也应带 `-f docker-compose.image.yml`。需要本地构建时，继续使用原有 `docker-compose.yml` 及本文后续构建步骤。

从旧版升级：填写实际已验收的 Emby 版本，例如 `.env` 中 `EMBY_AUTH_VERIFIED_VERSION=4.10.3.0`；使用镜像版 Compose 时将 `IMAGE_TAG` 改为 `2026.12.05-3` 或 `latest`，然后执行 pull 和 `up -d --force-recreate`。只执行 restart 不会重新加载 `.env` 或拉取新镜像。唯一管理员支持不需要额外开关或配置服务密钥。

## 接口核实与权限边界

核实日期：2026-12-05。官方资料、源码版本及实测差异见 [SOURCES.md](SOURCES.md)，实测结果见 [VALIDATION.md](VALIDATION.md)。

本版没有使用不存在的 `/Users/Me`，也没有假设 item 有 `PlayAccess` 字段。真实 Emby 测试发现：普通用户可读取其他用户资料；不可见媒体的 PlaybackInfo 仍可返回媒体源；开启跨用户遥控后 Sessions 可包含其他用户。因此这些接口的单个 200 均不足以授权。

检查顺序如下，每次请求都重新执行，无授权或直链缓存：

1. 读取用户 Token 与 DeviceId，拒绝缺失、冲突的凭证。不信任客户端提供的 UserId。
2. 检查公开服务器版本与配置验收版本完全一致，且属于代码已实测版本集合。
3. 使用请求者 Token 调用管理员专用 `/Auth/Keys`。403 时进入普通用户路径：使用无 DeviceId 过滤的 Sessions，要求只有一个用户、包含请求 DeviceId、没有附加用户，且用户不是管理员或跨用户遥控用户。200 时进入管理员身份确认：读取完整服务 API Key 列表，若请求 Token 在其中则拒绝；再以相同 Token 调用管理员专用 `/Users/Query`，要求完整用户列表中恰好一个管理员，才确定其用户 ID。401、重定向、异常响应不作为普通用户回退依据。
4. 使用相同 Token 读取已确认用户的策略。要求非禁用、允许播放、允许远程访问，且角色与身份确认结果一致。资料读取成功本身不是身份认证，管理员身份也不替代播放授权。
5. 使用相同 Token 调用 `/Items?Ids=...&Recursive=true&Fields=MediaSources,Path&Limit=2`，**不传 UserId**，由 Emby 按 Token 自身上下文过滤资源。要求目标精确出现且不是目录；没有全库查询或遍历。
6. 使用相同 Token 请求 `/Items/{id}/PlaybackInfo`，**不传 UserId**、禁止转码和自动打开流。要求无 ErrorCode；精确选择指定 MediaSourceId，并与目标 item 的 MediaSources 交叉检查。未指定时只接受唯一媒体源；禁止猜选。
7. 只使用该媒体源 Path。远程 URL 必须精确命中配置的 origin 和 `/d/` 前缀；本地 `.strm` 必须通过可选只读目录映射读取。
8. 向管理员配置的内部 OpenList API 发起文件信息请求，验证 HTTP 状态、业务 `code=200`、对象结构、`is_dir=false`、`provider=QuarkTV`、非空 raw_url，再检查外部目标。
9. 返回 302，带 `Cache-Control: no-store` 和 `Referrer-Policy: no-referrer`，正文为空。

| 检查 | 实施依据 | 失败行为 |
|---|---|---|
| Token 有效、未撤销 | 使用原 Token 的管理员接口或 Sessions 请求，由 Emby 验证；排除服务 API Key | 401/403，无 Location |
| 用户能访问资源 | Emby 自身当前用户上下文的 Items 精确查询 | 403，无 OpenList 调用 |
| 用户能播放 | 读取明确的 EnableMediaPlayback 等策略；未知规则拒绝；再请求 PlaybackInfo | 403 |
| 指定源归属和可直连性 | 两个 Emby 响应的媒体源 ID 交叉检查；检查直接播放/流能力和所需请求头 | 403/422 |

这不是完整重建 Emby 权限系统。下列未能可靠执行的策略直接拒绝：访问时间表、并发流限制、远程码率限制、分级限制、标签筛选、未分级限制、排除子目录、RestrictedFeatures、非默认认证插件。只支持已实测的媒体库级可见性限制。普通用户路径仍拒绝跨用户遥控和混合用户会话。明确的失败优先于放行不确定请求。

### 管理员支持的边界

管理员不再因角色本身被拒绝，但必须能确认其具体身份。当前支持**整个 Emby 服务器只有一个管理员账户**的场景，隐藏或已禁用的管理员账户也计数；其他普通用户在线不影响这个管理员的播放。

身份依据是：Emby 管理员专用接口认可请求 Token 的管理能力，完整 API Key 列表排除服务密钥，再由完整用户列表确定唯一管理员。这里只使用客户端自己的用户 Token，没有配置另一个管理员密钥，也不信任客户端声明的 UserId/DeviceId。随后仍检查该管理员自己的禁用、播放、远程访问、资源和媒体源权限。

为证明列表完整性，两类列表最多各 256 条，必须有一致的 TotalRecordCount；分页未完整、模型异常、无法读取管理接口、存在多个管理员都会明确失败。不会从多个管理员中猜选，也不会忽略隐藏/禁用管理员来凑成唯一管理员。多个管理员的可靠 Token→用户身份绑定尚未实现，不能声称该场景已经支持。

排除 API Key 时会以请求者本身已有的管理权限读取服务密钥列表。响应只在请求内存中处理，不缓存、不记录、不返回客户端。此流程只调用查询接口，不发起登录、会话控制或用户/权限修改请求。

Emby 服务器或 Nginx 若还实施来源 IP、地域、额外认证或其他全局规则，必须让这些规则覆盖新入口，并完成真实验收；内部 API 请求的来源是容器，不能宣称自动保留客户端 IP 语义。无法确认时保持签发开关关闭。

### OpenList 的重要限制

官方 `/api/fs/get` 只定义 `path`、`password`；本服务不发送虚构的强制刷新参数。每次重新调用 API，OpenList 自身可能仍有驱动缓存，其有效性由 OpenList 负责。

官方响应的 `header` 是页面 HTML 元数据，**不是下载请求头**。该 API 没有完整暴露 `model.Link.Header`，所以仅拿到 raw_url 不能证明任意驱动无需 Cookie。当前官方 QuarkTV 下载分支返回不附带 HTTP 请求头的 Link，本版据此仅接受 `provider=QuarkTV`，仍要求部署者完成无 Cookie/特殊头的真实验收并显式设置 `OPENLIST_DIRECT_VERIFIED=true`。其他驱动、未知变体或改版保持拒绝。若驱动需要 Cookie、Referer、特殊 UA、IP 绑定、转码分支，或验收失败，不得开启此开关。

请在 OpenList 中将 QuarkTV 的视频链接方式设为**原文件下载链接**，不选择网盘转码流。关闭该挂载的本地代理/WebProxy；返回 OpenList 自身 `/p/` 或 `/d/` 地址会被拒绝。推荐配置真实 CDN 域名白名单，避免误把第三方中转地址当作最终直链。配置改变或 OpenList 升级后重新验收。

## 架构

```mermaid
sequenceDiagram
    participant C as Emby 客户端
    participant N as 宿主机 Nginx
    participant P as 本代理
    participant E as Emby
    participant O as OpenList
    participant Q as Quark/CDN
    C->>N: original 播放请求 + 用户凭证
    N->>P: 保留路径、参数和认证头
    P->>E: 同一用户 Token 的身份、策略、资源、播放源检查
    E-->>P: 已授权资源与媒体源
    P->>O: 文件路径 + 服务端 OpenList Token
    O-->>P: raw_url
    P-->>C: 302 no-store
    C->>Q: 原文件及 Range 请求
    Note over C,E: 其他 API 继续由 Nginx 直达 Emby
```

## 配置

复制 `.env.example` 为 `.env`，在本地编辑；权限建议 `chmod 600 .env`。不要将 `.env` 加入版本库，也不要将含密钥的 `docker compose config` 输出发到公共渠道。

| 变量 | 类型 / 默认值 | 必填及说明 |
|---|---|---|
| APP_HOST | 字符串，`0.0.0.0` | 容器监听地址；建议保持默认，健康检查访问 127.0.0.1 |
| APP_PORT | 整数，`8080` | 容器监听端口，与 Compose 映射联动 |
| HOST_PORT | 整数，`18091` | 仅 Compose 使用，宿主机绑定 127.0.0.1；修改时同步 Nginx |
| EMBY_URL | URL，无默认 | **必填**，内部服务基址，示例 `http://host.docker.internal:8096/emby`；有子路径时包含它 |
| OPENLIST_URL | URL，无默认 | **必填**，内部 API 基址，不包含 `/api/fs/get` |
| OPENLIST_TOKEN | 字符串，无默认 | **必填**，OpenList 的 Authorization 值，原样发送，不自动添加 Bearer；推荐限制到所需目录的账号 |
| OPENLIST_ORIGINS | 逗号分隔 origin，无默认 | **必填**，示例 `https://pan.example.com,https://pan2.example.com:8443`；不允许路径、查询、通配符 |
| EMBY_AUTH_VERIFIED_VERSION | 字符串，空 | 空则 503；填写实际已验收版本 `4.9.1.80` 或 `4.10.3.0`，必须与服务器完全匹配；其他版本拒绝 |
| OPENLIST_DIRECT_VERIFIED | 布尔，`false` | 真实确认 QuarkTV 原文件无需 Cookie/特殊请求头后才设 `true`；否则 503 |
| UPSTREAM_TIMEOUT | 秒数，`8` | `0 < 值 <= 120`；单次 httpx 超时及 DNS 超时，整个请求另限制为该值 × 8 |
| MAX_CONCURRENCY | 整数，`16` | 1–256，实际执行的请求上限及连接池上限；Uvicorn 总连接/任务另限制为其 2 倍，backlog 64 |
| QUEUE_TIMEOUT | 秒数，`0.2` | `0 < 值 <= 5`，等候执行槽位的上限，拥挤时 503 |
| LOG_LEVEL | 枚举，`info` | debug/info/warning/error/critical；禁用可能泄密的 trace；禁用访问日志及 httpx/httpcore 日志 |
| DIRECT_HOST_ALLOWLIST | 逗号分隔主机，空 | 空表示任何公网 HTTPS 目标；强烈建议限定实际 CDN 域名，支持精确主机、`*.example.com`，不包含 URL 或端口 |
| STRM_PATH_MAPPINGS | JSON 数组，`[]` | 可选，只读 STRM 根目录映射，见下文 |

不使用 Emby 服务密钥：所有 Emby 数据请求均携带请求者 Token，绝不以管理员成功读取来替代用户授权。缺少必填项或配置类型错误会启动失败，并给出不包含配置值的提示。

### 宿主机运行 Emby / OpenList

Compose 已提供 Linux `host-gateway`：

```dotenv
EMBY_URL=http://host.docker.internal:8096/emby
OPENLIST_URL=http://host.docker.internal:5244
OPENLIST_ORIGINS=https://pan.example.com
```

宿主机服务若只监听 `127.0.0.1`，bridge 容器不能通过 host-gateway 访问这个回环监听。需要服务监听 Docker 网桥可达地址，并通过防火墙仅允许必要的 Docker 子网；不要向互联网开放内部服务端口。不切换为 host 网络。

### Emby / OpenList 也是 Docker 容器

将本服务加入它们已有的用户自定义 bridge 网络；保留默认网络也可以：

```yaml
# docker-compose.override.yml，按自己的实际网络名填写
services:
  redirect:
    networks: [default, media]
networks:
  media:
    external: true
    name: your_existing_media_network
```

```dotenv
EMBY_URL=http://emby:8096/emby
OPENLIST_URL=http://openlist:5244
```

`emby`、`openlist` 必须是该网络可解析的服务名/别名。这里用容器端口，不用宿主机发布端口。

### 可选本地 STRM 只读挂载

隔离测试中实际观察到：item.Path 为 `/media/audit/Audit.strm`，MediaSources[].Path 已是 STRM 内的远程 URL。本服务优先使用选中源的 Path，不假设所有版本都一样。

若实际选中源的 Path 是本地 `.strm`，添加挂载：

```yaml
services:
  redirect:
    volumes:
      - /srv/strm:/strm:ro
```

```dotenv
STRM_PATH_MAPPINGS='[{"emby":"/media/strm","local":"/strm"}]'
```

`emby` 是 Emby 自己看到的 Linux 绝对目录；`local` 是本代理容器内只读目录。支持多个映射，较长前缀优先。只读单个、最多 16 KiB 的 UTF-8/带 BOM STRM；只接受单行 URL。不遍历目录，不访问任意宿主机路径。检查真实路径、逐级拒绝符号链接，使用 Linux 目录文件描述符和 O_NOFOLLOW 防止打开时的符号链接替换。映射目录及其内容应由可信管理员维护。没有映射或来源信息就返回 422，不猜网盘路径。

## 构建、启动和更新

在项目根目录执行。Compose v2，Linux bridge 网络，无数据库或其他生产容器：

```bash
cp .env.example .env
chmod 600 .env
# 编辑 .env：填写真实服务地址、Token 和 origin；先保持两项验收开关关闭。
docker compose build --pull
docker compose up -d
docker compose ps
curl --fail http://127.0.0.1:18091/healthz
docker compose logs --tail=100 -f redirect
```

健康检查只验证本进程，不联系 Emby、OpenList 或互联网；开关未启用时也可健康，播放入口会明确 503。先在本地入口完成验收，再接入 Nginx。

生产镜像使用固定 digest 的官方 Python 3.13 slim-trixie，依赖完整固定在 `requirements.lock`，使用预编译 wheel，无需在宿主机编译。单 worker，UID/GID 10001，无额外 capabilities，只读根文件系统，8 MiB `/tmp`，128 MiB 内存限制，最大 64 进程，SIGTERM 最多等待 15 秒。镜像中只有应用、依赖、验收工具，没有 `.env`、用户 Token、测试账号或 STRM 数据。

更新前保留当前源码与 `.env` 的私有备份，并给当前镜像加本地回滚标签：

```bash
docker image tag emby-openlist-redirect:local emby-openlist-redirect:rollback
# 替换为审查过的新项目文件，保留自己的 .env
docker compose build --pull
docker compose up -d --no-deps redirect
curl --fail http://127.0.0.1:18091/healthz
```

应用回滚：恢复旧 `.env` 和源码配置，然后：

```bash
docker image tag emby-openlist-redirect:rollback emby-openlist-redirect:local
docker compose up -d --no-build --force-recreate redirect
```

查看/停止：

```bash
docker compose logs --tail=100 redirect
docker compose stop
docker compose down
```

不要对含密钥的 `.env` 或 inspect 输出做公开粘贴。正常拒绝日志仅包含固定原因码和状态，例如 `request_denied reason=item_not_accessible status=403`，没有 item 名、完整 URL、查询参数、Token、旧 sign 或 Location。日志按 5 MiB × 2 文件轮转。

## Nginx 接入与回滚

[nginx/redirect.conf](nginx/redirect.conf) 是可嵌入现有 HTTPS `server` 块的片段，不替换整个站点。默认目标 `127.0.0.1:18091`。保留你原有的 `location /` / Emby upstream、HTTPS、WebSocket、登录等配置。增加片段时，原文件请求一旦被接管，失败就明确返回错误，不转交 Emby 中转。

1. 备份当前站点配置。将该片段复制到管理员选择的配置目录，在现有对应 server 内 `include`，或直接粘贴其 location。不要在 `http` 外错误嵌套。
2. 检查原配置：最长前缀 `location ^~ /emby/` 或 `^~ /videos/` 会阻止正则 location；普通正则按出现顺序匹配，必须让此精确播放正则先于能覆盖它的其他正则。不要不加审查地改动 `^~`。
3. `location /` 中单独配置的 `allow/deny`、auth_request、限流等不会自动继承到新的同级 location。相关安全规则应由 server 级或共用 include 覆盖新入口；确认前保持直链开关关闭。
4. 正则 location 的 proxy_pass **不带 URI，也不加尾随斜杠**，保留原始路径和查询参数。片段转发认证头和 Range，关闭 proxy_redirect、缓存、错误拦截和缓冲，不把 Location 改回 Emby。
5. `UPSTREAM_TIMEOUT` 增大时，将 `proxy_read_timeout` 调整为大于整个请求限制（8 × 超时，默认 64 秒）。

```bash
sudo nginx -t
sudo systemctl reload nginx
```

检查正常用户的 original 请求由代理返回 302，而 `/Items/.../PlaybackInfo`、`/Sessions/Playing/Progress`、海报、HLS 等仍命中 Emby。片段默认关闭该入口 access_log，并把错误日志降到 crit，防止 Nginx 在上游错误时记录含 Token 的请求行。其他现有 Emby location 的日志也需由你按原有策略脱敏。

如需访问日志，可在 `http` 层定义仅含 `$request_method $uri $status` 的专用格式，在此 location 使用；不要记录 `$request`、`$request_uri`、`$args`、认证头或 `$upstream_http_location`。

Nginx 回滚：移除新 include/location 或恢复备份，执行 `nginx -t` 成功后 reload。原文件播放恢复为原先 Emby 路由；其余现有路由无需更改。

## 自动化测试

不访问外部 API 的单元/协议测试：

```bash
docker build --target test -t emby-openlist-redirect:test .
docker run --rm --read-only --tmpfs /tmp emby-openlist-redirect:test
```

默认真实 Emby 测试会跳过。覆盖凭证形式、无权访问/播放、多媒体源、旧 sign、路径编码、域名伪装、穿越、IP 目标、OpenList 超时/业务码/非 JSON/异常结构、GET/HEAD、日志脱敏、只读 STRM 和默认关闭行为。

**真实鉴权集成测试（会初始化和修改专用的临时 Emby，严禁指向生产实例）：**

```bash
docker compose -p redirect-audit -f tests/compose.emby.yml up -d emby-audit
docker compose -p redirect-audit -f tests/compose.emby.yml run --build --rm runner
docker compose -p redirect-audit -f tests/compose.emby.yml down
```

使用独立配置 tmpfs、两份合成 STRM、仅绑定 127.0.0.1:28096 的测试端口。每次重测前先 `down` 后再 `up`，不复用初始化状态。真实 Emby 接口、账号、策略、撤销流程均未 Mock；OpenList 与 CDN 仍为合成响应，不能据此声称 Quark 可播放。运行器无现有服务器凭证。不要把 `LIVE_EMBY_DISPOSABLE=YES` 用于已有服务器。

默认夹具使用 Emby 4.9.1.80。验证 4.10.3.0 时，可在 Linux 终端选择其已核查官方镜像：

```bash
export LIVE_EMBY_IMAGE='emby/embyserver:4.10.3.0@sha256:b5c1a00316672f54d91fbc96b8e5376d6a06590ddf728fcb7dd59976bbf8bab5'
export LIVE_EMBY_VERSION=4.10.3.0
docker compose -p redirect-audit410 -f tests/compose.emby.yml up -d emby-audit
docker compose -p redirect-audit410 -f tests/compose.emby.yml run --build --rm runner
docker compose -p redirect-audit410 -f tests/compose.emby.yml down
unset LIVE_EMBY_IMAGE LIVE_EMBY_VERSION
```

两种夹具共用本机 28096 端口，顺序运行并清理即可。正式回归测试不替换生产版本允许列表。

Nginx 片段语法验证：

```bash
docker run --rm \
  -v "$PWD/tests/nginx.conf:/etc/nginx/nginx.conf:ro" \
  -v "$PWD/nginx/redirect.conf:/etc/nginx/snippets/redirect.conf:ro" \
  nginx:stable-alpine nginx -t
```

## 你的真实环境验收

本项目不使用你的 Emby/OpenList 凭证，也不部署或修改现有服务器。以下必须由你在自己的环境执行；它们与本项目已执行的隔离测试是不同层级。

先核对版本和策略范围。在代理尚未接入公开 Nginx 的阶段，临时在 `.env` 填实际版本，例如 `EMBY_AUTH_VERIFIED_VERSION=4.10.3.0`（服务器为 4.9.1.80 时填写该值）、`OPENLIST_DIRECT_VERIFIED=true` 用于本机验收；若任一真实检查失败，立即恢复为空/false，不能上线。验收开关是部署者对限定行为的确认，不是绕过其他检查的授权。

从一个**真实普通用户或满足唯一管理员条件的播放请求**获取 item ID、MediaSourceId、DeviceId、用户 Token。使用只显示安全结果的工具（Token 在终端隐藏输入，不写命令行）：

```bash
docker compose exec \
  -e TEST_PROXY_URL=http://127.0.0.1:8080 \
  -e TEST_ITEM_ID=2777 \
  -e TEST_MEDIA_SOURCE_ID=填写真实源ID \
  -e TEST_DEVICE_ID=填写该用户会话的真实DeviceId \
  redirect python -m tools.accept
```

如果修改了 APP_PORT，相应修改 TEST_PROXY_URL。验收工具逐次执行代理 GET/HEAD、无凭证/无效凭证检查，然后用**新的、不含 Emby 凭证/Cookie 的客户端**对 Location 请求 `bytes=0-0` 和 `bytes=1048576-1048576`，每次最多读取一个字节，要求 206 与准确 Content-Range。影片应大于 1 MiB。不自动跟随额外重定向，不输出 Location、签名或 Token；若目标还需要其他跳转/请求头，则验收失败。工具不代表你的实际客户端一定正确保留 Range。

还需完成：

1. 正常普通用户或唯一管理员在实际 Emby 客户端播放；DevTools/抓包确认 original 返回 302，随后视频请求直接到 Quark/CDN，未拼接 Emby Token。
2. 空 Token、随机 Token 均无 Location；在 Emby 撤销一个测试用户会话后，用原 Token 重试，下一次必须被拒绝。注意不要撤销正在使用的管理员会话。
3. 用无目标媒体库权限的独立账号测试同一个 item，必须拒绝；用可见但禁播的账号测试，必须拒绝。再伪造 MediaSourceId、DeviceId 和 UserId，必须不能扩大权限。
4. 对真实播放持续观察 Nginx、Emby、代理容器网络计数及客户端请求。代理和 Emby 只有短小控制请求，没有随影片时长增长的视频吞吐。OpenList 也不应充当视频中转。
5. 登录、媒体库、海报、PlaybackInfo、进度上报及 WebSocket 保持原行为。
6. 用目标客户端多次拖动、暂停再播放，确认其向 CDN 发起 Range 并正确得到 206；验证跨过直链有效期后的重新播放行为。已签发地址过期后，客户端应重新发起 original 请求以获取新链。
7. 确认不带 Cookie、特殊 UA/Referer 仍能访问，不是只有服务器 IP 可以访问。配置 DIRECT_HOST_ALLOWLIST 为实际终点主机范围。若网盘/CDN要求额外条件，保持关闭并使用原链路。

此后才接入 Nginx。遇到 `unsupported_user_policy`、`identity_unavailable` 等不是可忽略提示；不要删除检查来强行放行。

## STRM 和路径编码

保留现有 STRM，不需要因旧 sign 过期批量重写。本服务只取允许 origin 的 `/d/` 后面的文件路径，忽略其查询参数，使用服务端 OpenList 凭证重新获取 raw_url；不会先访问旧签名地址。网盘文件移动、改名、挂载路径改变仍需更新相应 STRM 路径并让 Emby 正常更新。

URL 路径按 UTF-8 **只解码一次**：支持中文、空格、emoji，`%20` 为空格，`%2520` 是文件名中的字面 `%20`。特殊文件名中的 `#`、`?`、`%` 应分别编码为 `%23`、`%3F`、`%25`。一个没有编码的 `?` 无法区分文件名与 URL 查询分隔符，不能猜测；未编码 `%` 的歧义/畸形转义直接拒绝。禁止 `.`/`..` 段、空目录段、反斜杠和控制字符。只精确移除 origin 与 `/d/`，不做宽泛替换。

## 安全与已知限制

- 302 后客户端必然可见最终地址。本代理不能撤销已签发的夸克直链，也不能阻止转发；地址有效期、IP/账号限制由网盘决定。它不提供彻底防盗链。
- 不签发 HTTP 目标，只接受 HTTPS。校验端口、userinfo、控制字符、配置的域名约束和 DNS **全部**返回地址；回环、私网、链路本地、保留地址、云元数据地址均拒绝。对管理员配置的内部 Emby/OpenList 地址允许私网，不把此信任扩展到 raw_url。
- 代理不连接、下载或探测 raw_url，只做 DNS/URL 检查。HTTP 上游不自动跟随任何重定向。客户端后来发生的 DNS 变化、CDN 再次跳转和第三方客户端自行转发请求头不受本代理控制；不能声称约束客户端最终网络行为。验收工具不携带 Emby 凭证访问 CDN。
- 已经签发的地址、已经开始的播放不会因 Token 撤销立即失效；撤销保证的是**下一次代理请求**重新鉴权。一次检查过程中策略变化也无法与签发形成 Emby 事务。
- 此版不支持完整的 Emby 策略、多个管理员的身份绑定、普通用户跨用户遥控或混合会话、未知 Emby 版本、其他 OpenList 驱动、Cookie/请求头依赖或需要客户端特殊 IP 的直链。不能可靠确认就失败。
- 浏览器播放还受 CDN CORS、编解码和客户端重定向实现影响；本服务不做转码或修复这些问题。主动请求转码、HLS 的客户端继续走原 Nginx → Emby，不能声称它们也会直链。
- GET 和 HEAD 都重新鉴权并返回同样类型的 302，无响应正文。302 没有视频 Content-Range；Range 应由客户端在重定向后发往源站。本服务不会篡改 Range，也不会代为读取源站数据。原始认证查询不会拼接到 Location。
- 本地 STRM 读取只支持 Linux 容器；Windows 宿主机可构建/测试 Docker 镜像，但不将 Windows 路径猜成 Linux 路径。私有上游 HTTPS 必须提供系统信任的有效证书，本服务没有关闭 TLS 校验的开关。

## 错误与排查

| HTTP | 常见原因码 | 处理 |
|---|---|---|
| 401 | credentials_required / device_id_required / ambiguous_credentials | 检查 Nginx 原始参数、认证头、真实会话 DeviceId |
| 403 | upstream_denied / item_not_accessible / media_playback_not_allowed / remote_access_not_allowed / user_disabled_or_policy_unknown / unsupported_user_policy / identity_unavailable / media_source_mismatch | 检查用户、会话和已支持的权限范围，不做管理员旁路 |
| 403 | administrator_identity_ambiguous | 服务器并非恰好一个管理员，无法确定请求者身份；隐藏或禁用管理员也计数 |
| 403 | administrator_identity_unavailable | 管理接口响应不完整、模型未知、超过 256 条或身份依据不足 |
| 403 | service_key_not_user_token | 请求使用的是 Emby 服务 API Key，应使用客户端登录得到的用户 Token |
| 422 | strm_mapping_required / source_path_unavailable / source_not_directly_playable | 核查选中媒体源、只读映射，拒绝猜路径 |
| 502 | upstream_http_error / upstream_invalid_response / openlist_business_error / direct_url_missing / direct_address_not_public / openlist_provider_not_supported | 检查内部地址、OpenList 挂载、真实直链模式及域名白名单 |
| 503 | emby_authorization_not_verified / emby_version_not_verified / openlist_direct_not_verified / busy | 完成限定范围验收、检查版本或降低并发；不要放宽未知版本 |
| 504 | upstream_timeout | 排查内部 API / DNS；适当调整超时及 Nginx 超时 |

客户端只看到固定原因码；不会收到上游正文、异常 URL 或堆栈。实际镜像体积、内存和未完成验收见 [VALIDATION.md](VALIDATION.md)。
