# Emby + OpenList 播放直链代理

单个 Python / FastAPI / httpx 容器。普通文件返回 302；可选的 HLS 兼容模式返回改写后的播放列表，视频分片始终由客户端直连 CDN。

**版本 2026.12.05-4：新增可选 HLS 播放列表兼容模式，鉴权改为有效登录账号即可解析媒体。升级需新增 EMBY_SERVICE_TOKEN；Hills + QuarkTV streaming 场景另设 HLS_COMPAT_MODE=true。2026.12.05-3 及更早版本不包含此功能。**

源码：[GitHub](https://github.com/SuchLovelyU/emby-openlist-proxy)；镜像：[Docker Hub](https://hub.docker.com/r/suchlovelyu/emby-openlist-proxy)。本版发布 linux/amd64 镜像，固定标签 2026.12.05-4，滚动标签 latest。既有服务器没有自动更新或部署。

## 使用已构建镜像

~~~bash
git clone https://github.com/SuchLovelyU/emby-openlist-proxy.git
cd emby-openlist-proxy
cp .env.example .env
chmod 600 .env
# 编辑 .env：填写 EMBY_SERVICE_TOKEN、OpenList 配置。
# 完成真实 CDN 验收后设 OPENLIST_DIRECT_VERIFIED=true；
# Hills + QuarkTV streaming 场景设 HLS_COMPAT_MODE=true。
docker compose -f docker-compose.image.yml pull
docker compose -f docker-compose.image.yml up -d
docker compose -f docker-compose.image.yml logs --tail=100 -f redirect
~~~

IMAGE_TAG 默认固定为 2026.12.05-4，也可设 latest。旧部署先备份原 .env、Compose 和镜像标签，补齐新配置后执行 pull 与 up -d --force-recreate；restart 不会重新加载环境变量。需要自行构建镜像时使用 docker-compose.yml，见后文。

## 本版变化与处理流程

Nginx 仍只分流这两种原文件播放入口：

~~~text
/emby/videos/{id}/original.{ext}
/videos/{id}/original.{ext}
~~~

1. 提取当前 Emby 用户 Token，调用 Emby 验证；每次重新鉴权。
2. 使用服务端配置的 EMBY_SERVICE_TOKEN 读取该条目的媒体源信息。
3. 按 MediaSourceId 选源；关联版本通过 Emby 返回的所属条目及源 ID、路径再次核对。未指定源时选择当前条目自己的唯一源，有歧义则失败。
4. 取得远程 STRM URL，或按显式映射读取只读挂载的本地 STRM。
5. 精确匹配允许的 OpenList origin 和 /d/ 前缀，对路径解码一次，丢弃旧 sign；调用 OpenList POST /api/fs/get 获取新的 raw_url。
6. 普通文件返回 no-store 的 302。
7. 开启 HLS_COMPAT_MODE 且 raw_url 路径以 .m3u8 结尾时，只获取有界的 VOD 媒体播放列表，将分片、AES-128 密钥和初始化段引用改成完整 CDN 地址，返回 HTTP 200 application/vnd.apple.mpegurl。客户端直接访问这些地址。

这个模式解决 Hills 在 302 后仍以 Emby 原 URL 为基址解析相对分片的问题。原文件入口可以是 original.strm；无需扩大 Nginx 路由到 HLS 分片。登录、海报、PlaybackInfo、进度、字幕和转码接口继续走原 Nginx → Emby。

## 账号认证规则

按本版需求，**持有有效 Emby 用户登录 Token 的账号可以解析任意已入库媒体条目**。本服务不检查该用户的媒体库访问、播放、远程访问、家长控制、码率、管理员或遥控权限。与旧版的按媒体权限授权行为不同。

EMBY_SERVICE_TOKEN 用于服务端元数据查询和列出服务器 API Key；客户端仍必须提供自己的用户登录 Token。缺失、无效、过期、注销/撤销的凭证会被拒绝；服务器 API Key 不能作为客户端用户凭证使用。通过 GET /Sessions 验证当前用户 Token，通过服务端 GET /Auth/Keys 排除 API Key；不依赖会话用户唯一性或管理员数量，不缓存认证结果。API Key 列表必须完整且不超过 256 条，异常或截断时返回 503。

支持 api_key / X-Emby-Token 查询参数，以及 X-Emby-Token、X-MediaBrowser-Token、Authorization: Emby Token="…"、X-Emby-Authorization: MediaBrowser Token="…" 请求头。可省略 DeviceId；多个互相冲突的凭证会拒绝。用户直接提供的 UserId 不参与鉴权或源选择。

在隔离容器中实测 Emby 4.9.1.80 和 4.10.3.0。旧 EMBY_AUTH_VERIFIED_VERSION 开关已经移除；不再要求人工填写版本来放行。

## HLS 范围与安全边界

- 默认 HLS_COMPAT_MODE=false；Hills + QuarkTV streaming 场景设 true，保留 OpenList 的 streaming 取链方式。
- 支持带 EXT-X-ENDLIST 的 UTF-8 VOD 媒体列表；支持相对、绝对、带签名 URL、字节范围、AES-128 KEY 与 MAP。普通 .m3u8 目标才进入该模式；无 .m3u8 后缀的链接仍按 302 处理。
- 本版对主播放列表、多码率子列表、直播、LL-HLS、DRM 和变量替换明确失败，不猜测或递归拉取。符合本次问题资源的普通 QuarkTV VOD 列表已由自动化用例覆盖。
- 服务只请求播放列表，不请求视频、分片、密钥或初始化段。GET 返回完整改写列表，即使客户端带 Range；HEAD 执行同样的认证与列表检查，返回相同类型及长度信息，响应体为空。客户端拖动时直接向 CDN 请求分片或 Range。
- 默认每份输入、输出列表最多 1 MiB，最多 4096 个 URI；最多跟随 3 次列表重定向，每一跳重新校验；整个 HLS 获取和改写受 UPSTREAM_TIMEOUT 限制。
- 列表目标及所有引用只接受 HTTPS 公网地址，支持额外 CDN 主机白名单。播放列表请求的 DNS 在实际建立 TCP 连接时再次验证，并连接验证后的 IP；TLS SNI、证书验证和连接池仍按原域名处理，防止 DNS 重绑定。
- 客户端凭证、Cookie、Range 不发给 CDN；上游 Set-Cookie 不会被转发到后续列表请求。不提供任意 URL/路径换链的公开接口。
- 管理员配置的 Emby/OpenList 地址可以是内部地址；网盘返回地址及列表引用适用独立的公网限制。没有用户认证/直链缓存，响应统一 no-store；日志只输出错误原因与状态，不记录 Token、签名、查询字符串或 Location。
- 302 的最终地址及 HLS 的分片地址对客户端可见，其有效期由网盘决定。本服务无法撤销已发出的网盘链接，最终地址可以被转发。
- OPENLIST_DIRECT_VERIFIED 是部署者完成 QuarkTV 无 Cookie/特殊头验收后的声明。fs/get 不提供驱动内部的 Link.Header；初版只接受 provider=QuarkTV，不推断其他驱动的要求。

## 配置

所有部署配置均为环境变量；缺少必填项或格式错误会启动失败，错误提示不回显配置值。

| 变量 | 类型 / 默认 | 用途 |
|---|---|---|
| APP_HOST | 字符串 / 0.0.0.0 | 容器监听地址 |
| APP_PORT | 整数 / 8080 | 容器端口 |
| HOST_PORT | 整数 / 18091 | Compose 宿主机端口，只绑定 127.0.0.1 |
| IMAGE_TAG | 字符串 / 2026.12.05-4 | 已构建镜像版 Compose 使用的标签 |
| LOCAL_IMAGE | 字符串 / emby-openlist-proxy:local-hls | 本地构建标签 |
| EMBY_URL | URL / 必填 | Emby 内部 API 基址，常用 http://host.docker.internal:8096/emby |
| EMBY_SERVICE_TOKEN | 密钥 / 必填 | Emby 后台创建的服务 API Key |
| OPENLIST_URL | URL / 必填 | OpenList 内部 API 地址 |
| OPENLIST_TOKEN | 密钥 / 必填 | 可读取目标挂载的 OpenList API Token |
| OPENLIST_ORIGINS | origin 列表 / 必填 | STRM 内 OpenList 公网 origin，逗号分隔，无 /d/ 和子路径 |
| OPENLIST_DIRECT_VERIFIED | 布尔 / false | 真实无特殊头播放验收后设 true |
| HLS_COMPAT_MODE | 布尔 / false | 为 .m3u8 启用列表兼容 |
| HLS_MAX_BYTES | 整数 / 1048576 | 输入和输出字节上限，1024～4194304 |
| HLS_MAX_REFERENCES | 整数 / 4096 | 列表 URI 数量上限，1～8192 |
| HLS_MAX_REDIRECTS | 整数 / 3 | 列表重定向次数，0～5 |
| UPSTREAM_TIMEOUT | 秒 / 8 | 单个上游请求及整个 HLS 阶段超时，最大 120 |
| MAX_CONCURRENCY | 整数 / 16 | 应用并发与连接池上限，1～256 |
| QUEUE_TIMEOUT | 秒 / 0.2 | 排队超时，最大 5 |
| LOG_LEVEL | 日志级别 / info | 应用日志级别 |
| DIRECT_HOST_ALLOWLIST | 主机列表 / 空 | 可选的精确主机或 *.example.com；不填写仍执行公网限制 |
| STRM_PATH_MAPPINGS | JSON 数组 / [] | 可选的本地 STRM 路径映射 |

OPENLIST_TOKEN 仅用于文件信息查询；无需用它配置 Emby 账号认证。常用鉴权最短配置新增一项 EMBY_SERVICE_TOKEN；使用 HLS 时再增加 HLS_COMPAT_MODE=true。

## 宿主机与 Docker 两种连接方式

宿主机上的 Emby/OpenList：

~~~dotenv
EMBY_URL=http://host.docker.internal:8096/emby
OPENLIST_URL=http://host.docker.internal:5244
~~~

Compose 已配置 Linux extra_hosts: host.docker.internal:host-gateway。宿主机的服务需监听容器可达的宿主机地址；只监听宿主机 127.0.0.1 时，bridge 容器无法经 host-gateway 访问。可在防火墙中限制只允许本机和所需 Docker 网段访问内部端口。

同一 Docker 网络上的服务：

~~~dotenv
EMBY_URL=http://emby:8096/emby
OPENLIST_URL=http://openlist:5244
~~~

将 redirect 加入 Emby/OpenList 所在的外部 bridge 网络，示例覆盖文件：

~~~yaml
services:
  redirect:
    networks:
      - media
networks:
  media:
    external: true
    name: your-existing-media-network
~~~

最后的 /emby 是 API 基址前缀；本项目会在其后追加 /Items 等路径。以实际可访问的 Emby 内部 API 基址为准。

## 保留现有 STRM

现有 STRM 无需批量重写。服务读取其中 URL 的文件路径，通过 OpenList API 重新取链，旧 sign 是否过期不影响此步骤。网盘文件移动或改名后，需要同步对应路径。

Emby 的媒体源已返回远程 URL 时，不需要挂载 STRM。只有返回本地 .strm 路径时才配置：

~~~dotenv
STRM_PATH_MAPPINGS='[{"emby":"/media/strm","local":"/strm"}]'
~~~

~~~yaml
services:
  redirect:
    volumes:
      - /srv/strm:/strm:ro
~~~

路径映射取决于 Emby 看到的目录和宿主机实际目录。只读取匹配目录内的单个 .strm，校验真实路径并使用 O_NOFOLLOW 逐级打开；禁止路径穿越和符号链接，不扫描目录。

## 本地构建、启动、更新和回滚

下面是供审查后自行部署的命令，本次交付没有在现有服务器执行：

~~~bash
cp .env.example .env
chmod 600 .env
# 编辑 .env：填写服务地址、两个服务 Token、允许的公网 origin。
# 完成真实 CDN 验收后设 OPENLIST_DIRECT_VERIFIED=true。
# Hills 场景另设 HLS_COMPAT_MODE=true。

docker compose build
docker compose up -d
docker compose ps
docker compose logs --tail=100 -f redirect
curl --fail http://127.0.0.1:18091/healthz
~~~

更新前保留镜像和配置：

~~~bash
docker tag emby-openlist-proxy:local-hls emby-openlist-proxy:previous-local
cp .env .env.previous
docker compose build
docker compose up -d --force-recreate
~~~

仅修改环境变量后也需要 up -d --force-recreate；restart 不会重载 env_file。回滚到本版之前保存的本地镜像：

~~~bash
cp .env.previous .env
LOCAL_IMAGE=emby-openlist-proxy:previous-local docker compose up -d --no-build --force-recreate
~~~

从旧权限版升级前请保存旧镜像、旧 Compose 和旧 .env，回滚时一并恢复。临时关闭 HLS 兼容只需设置 HLS_COMPAT_MODE=false 并重建容器；届时 .m3u8 恢复 302 行为。

~~~bash
docker compose stop
docker compose down
~~~

镜像非 root 运行，支持只读根文件系统；无外部请求的 /healthz 为健康检查。关闭时释放 HTTP 连接池；有界并发和有界等待，满载返回 503。日志通过 Docker stdout/stderr 输出，有轮转配置。HLS 模式会增加小型列表和 DNS 检查的开销，内存按并发和列表上限增长；真实本地构建测量见 VALIDATION.md。

## Nginx 接入

将 nginx/redirect.conf 中的 location 嵌入现有 HTTPS server 块，保留现有证书、location /、WebSocket 和其他路由。目标为 127.0.0.1:18091，和 Compose 的宿主机端口一致。原文件正则中的 proxy_pass 不带 URI、不加尾随 /，因此保留原始路径、参数和鉴权头；proxy_redirect off 保留 CDN Location，proxy_cache off 和 no-store 防止共享缓存。

不要将 /PlaybackInfo、master.m3u8、字幕或 media-*.ts 一起导入该代理。HLS 兼容模式仍经原来的 original.* 入口；正确的绝对分片 URL 直接指向 CDN。

已有 ^~ 前缀 location 可能阻止正则匹配；多个正则 location 按配置顺序选择。检查 nginx -T 的实际配置及重复 server 块。敏感入口关闭 access_log，error_log 设置 crit 避免错误日志带查询参数。其他 Emby 路由如需脱敏日志，可在 http 块定义：

~~~nginx
log_format emby_safe '$remote_addr [$time_local] $request_method $uri $status $body_bytes_sent $request_time';
~~~

在原 Emby server 中使用 access_log /var/log/nginx/emby-safe.log emby_safe;，避免含 $request、$request_uri、$args、鉴权头或 $sent_http_location 的格式。

~~~bash
sudo cp /etc/nginx/sites-available/emby /etc/nginx/sites-available/emby.before-proxy
sudo nginx -t
sudo systemctl reload nginx
~~~

回滚时恢复备份，再执行 nginx -t 和 reload。保留原 HTTPS、WebSocket、登录路由配置。

## 自动化与真实环境验收

运行无需外部 Emby/OpenList 的测试：

~~~bash
docker build --target test -t emby-openlist-proxy:local-hls-test .
docker run --rm --read-only --tmpfs /tmp:rw,noexec,nosuid,size=16m \
  emby-openlist-proxy:local-hls-test python -m pytest -q -p no:cacheprovider
~~~

真实 Emby 测试只允许隔离的新容器，测试会创建账号和媒体库：

~~~bash
LIVE_EMBY_IMAGE=emby/embyserver:4.10.3.0 LIVE_EMBY_VERSION=4.10.3.0 \
  docker compose -p local-auth-test -f tests/compose.emby.yml up -d emby-audit
LIVE_EMBY_IMAGE=emby/embyserver:4.10.3.0 LIVE_EMBY_VERSION=4.10.3.0 \
  docker compose -p local-auth-test -f tests/compose.emby.yml run --build --rm runner
docker compose -p local-auth-test -f tests/compose.emby.yml down
~~~

部署后可使用 tools/accept.py；Token 通过隐藏输入，不放命令行：

~~~bash
export TEST_PROXY_URL=http://127.0.0.1:18091
export TEST_ITEM_ID=2777
export TEST_MEDIA_SOURCE_ID=mediasource_2777
# HLS 兼容响应使用 true；普通文件使用 false。
export TEST_EXPECT_HLS=true
python -m tools.accept
~~~

人工验收：

1. 有效普通账号和管理员均能播放；按本版规则，受媒体库/播放权限限制但登录凭证有效的账号也能解析条目。
2. 缺失、无效和注销后的 Token 均不能取得链接或列表；服务 API Key 作为客户端凭证被拒绝。
3. HLS 模式下，Hills 访问分片的域名属于夸克/CDN，Emby 不再收到本次错误的 media-*.ts 请求；拖动播放正常。
4. 普通文件 302 后客户端向 CDN 发 Range，播放与拖动正常。
5. Emby 和本代理没有持续承载视频流量；原有登录、海报、进度上报正常。
6. 在真实 QuarkTV 上验证新链接不依赖 Cookie 或特殊请求头。

本地隔离鉴权及合成 HTTP/Range/HLS 回归的结果见 VALIDATION.md。新兼容模式尚未部署到用户服务器，也尚未进行真实 Hills + QuarkTV 的端到端验收；这些项目保留为待验收项。
