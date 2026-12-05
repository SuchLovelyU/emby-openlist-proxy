# 接口与实现依据

本地修改核查日期：2026-12-05。源码依赖版本固定在 requirements.lock；这些链接用于接口与行为核对，文档结论以本版的隔离实测为补充。

| 资料 | 本版使用方式 |
|---|---|
| [Emby Sessions](https://dev.emby.media/reference/RestAPI/SessionsService/getSessions.html) | 使用请求者的用户 Token 发 GET /Sessions，验证凭证当前有效；不再推断唯一用户、管理员数量或检查媒体策略 |
| [Emby API Key](https://dev.emby.media/doc/restapi/API-Key-Authentication.html) | 服务端配置 API Key 读取元数据；GET /Auth/Keys 返回完整密钥列表以排除客户端 API Key；密钥和用户登录 Token 用途分离 |
| [Emby Items](https://dev.emby.media/reference/RestAPI/ItemsService/getItems.html) | 按 Ids / Fields=MediaSources,Path 查询单个条目，不扫描全库；本版使用服务端凭证，按需求跳过用户媒体访问策略 |
| [Emby GET PlaybackInfo](https://dev.emby.media/reference/RestAPI/MediaInfoService/getItemsByIdPlaybackinfo.html) | 元数据 GET，使用服务 API Key；不发 POST IsPlayback，不触发主动播放或重建播放权限系统 |
| [OpenList FsGet 官方源码](https://github.com/OpenListTeam/OpenList/blob/main/server/handles/fsread.go) | POST /api/fs/get，检查 HTTP 状态、code、data、is_dir、provider、raw_url；header 为 HTML 元数据，不将其当下载请求头 |
| [QuarkTV 驱动](https://github.com/OpenListTeam/OpenList/tree/main/drivers/quark_uc_tv) | download 与 streaming 返回不同类型的 URL；保留 streaming 时可得到 HLS，兼容模式处理 VOD 媒体列表 |
| [RFC 8216](https://www.rfc-editor.org/rfc/rfc8216) | 相对 URI 按播放列表有效地址解析；KEY/MAP 的 URI 属性同样改写。首版主动限制为带 ENDLIST 的 VOD 媒体列表，不递归处理主列表、直播、LL-HLS 或 DRM |
| [httpcore 1.0.9 NetworkBackend](https://github.com/encode/httpcore/blob/1.0.9/httpcore/_backends/base.py) / [连接与 TLS](https://github.com/encode/httpcore/blob/1.0.9/httpcore/_async/connection.py) | CDN 专用 network backend 在连接时解析与验证公网 IP，再由 AnyIOBackend 连接字面量 IP；httpcore 仍按原始 hostname 设置 TLS SNI 和验证证书 |
| [httpx HTTP transport](https://github.com/encode/httpx/blob/0.29.0/httpx/_transports/default.py) | 唯一私有适配点为 AsyncHTTPTransport._pool._network_backend；测试验证 dial IP、原域名 Host/SNI、证书验证和重绑定拒绝，升级版本需重验 |
| [Nginx location](https://nginx.org/en/docs/http/ngx_http_core_module.html#location) / [proxy_pass](https://nginx.org/en/docs/http/ngx_http_proxy_module.html#proxy_pass) | 精确支持的 original.* 正则；proxy_pass 不带 URI，保留路径与参数；说明正则顺序及 ^~ 的影响 |
| [Nginx proxy_redirect](https://nginx.org/en/docs/http/ngx_http_proxy_module.html#proxy_redirect) / [proxy_cache](https://nginx.org/en/docs/http/ngx_http_proxy_module.html#proxy_cache) | 不改写 CDN Location、不缓存敏感响应；HLS 兼容仍只占用原文件入口 |

本版授权模型是需求变更后的“有效登录账号即可解析媒体”。旧版关于逐条媒体权限、唯一管理员、版本人工验收开关的设计说明不再适用于本版代码。真实 Emby 测试覆盖受限账号放行、无效凭证、注销后拒绝与 API Key 排除；不会用管理员元数据读取成功来证明用户 Token 有效。

运行环境的原文件/媒体信息状态可能改变 Emby 返回的源集合；关联版本测试要求核实所属条目和路径。HLS 调试已发现客户端保留原 Emby URL 为分片基址的现象，新模式通过输出绝对 URI 规避该差异。客户端日志与旧签名均未纳入交付文件。
