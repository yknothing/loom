# doocs/md 构建产物「粘贴图片」上传目标静态追踪报告

- 分析对象：/Users/th/Services/doocs-md （nginx 9090 的 root，location /md/ 以 alias 指向同一目录）
- 生效构建：index.html 引用 /md/static/js/md-index-nXWNnmVW.js （mtime 2026-06-16 11:34，三个 index chunk 中最新；旧的两份 md-index-DaJtEze1.js / md-index-CkaL3z-t.js 已不被引用）
- 方法：只读阅读压缩产物，未联网、未修改任何被分析文件
- 引用约定：产物被压成超长单行，故用「文件:行号 (字节偏移)」定位，可用 rg -b 复现

---

## 0. 结论先行

1. 贴图上传目标**只由存储键 imgHost 决定**，默认值 default 对应的 URL 是**硬编码常量** https://md-api.doocs.org/upload （doocs 云 API），与 9090 / 8800 上的本机服务**没有任何关系**。
2. 整棵产物树里 **grep md/upload 命中数为 0**，也没有 :8800 / 100.127.120.38 / localhost 字面量。也就是说：服务端把 /md/upload 修好，**这个前端一次都不会命中它**。
3. 唯一可能打到本机 9090 的配置是 imgHost=formCustom（「自定义代码」图床）且沿用内置默认模板 → POST ${window.location.origin}/upload → 实际 http://100.127.120.38:9090/upload （**origin 根路径、绝对地址、不带 /md/ 前缀**）。
4. **SVG 在任何配置下都进不到 fetch**：客户端白名单只放行 gif/jpg/jpeg/png/webp（md-utils-CDPP0x0m.js:4），SVG 会在发请求之前就被拦下并提示「请上传 GIF/JPG/JPEG/PNG/WEBP 格式的图片」，不可能表现为 Failed to fetch。
5. Failed to fetch 是浏览器 fetch() 在网络层 reject 的 TypeError.message，被 Ee() 的 catch 用 Q.error(e.message) **原样**弹出（md-index-nXWNnmVW.js:756）。因此它只能来自：目标主机 DNS 失败 / 连接被拒 / 不可达 / CORS 预检失败。
6. **存储层其实不是 localStorage，而是 IndexedDB**（db=doocs-md，stores=documents/settings/secrets/cache/meta）；localStorage 只用于首启迁移与 IndexedDB 不可用时的降级。所以「服务端读不到用户 localStorage」这个前提要修正为「读不到 per-origin 的 IndexedDB」，同样是服务端盲区。
7. **容易踩的副作用**：只要用户**粘贴过一次图片**，Ce() 就会把 imgHost 写成 default 并落盘（md-index-nXWNnmVW.js:756 @189986）。即使用户从未打开过图床设置面板，也会被永久钉在「内置云图床」。

根因假设（与全部证据一致）：用户浏览器里 imgHost=default（或缺失→被 Ce() 写成 default），贴图 POST https://md-api.doocs.org/upload ，该 Mac 网络下不可达 → Failed to fetch。

---

## 1. 常量来源：不可配置的外网地址

### 1.1 三个构建里都是同一个硬编码常量

~~~js
// md-index-nXWNnmVW.js:2  (byte 13212)
na=`https://md-api.doocs.org`.replace(/\/$/,''),ra=`account_token`;function ia(){return!!na}
~~~

对照另外两份（均未被引用）：md-index-DaJtEze1.js 同一位置为 na=`https://md-api.doocs.org`...；md-index-CkaL3z-t.js 为 Hs=`https://md-api.doocs.org`.replace(...),Us=`account_token`;function Ws(){return!!Hs}。三份构建完全一致，说明这是 fork 后写死的上游常量；index.html 里也没有任何运行时注入脚本（无 window.__MD_CONFIG__ 之类）。

### 1.2 md-file chunk 如何拿到它

~~~js
// md-file-Bduk5eaL.js:2  (文件头 import)
import{it as l,rt as u,tt as d}from"./md-index-nXWNnmVW.js"
~~~

对应 index chunk 尾部导出表：ia as it（开关）、na as rt（base URL）、la as tt（token 键）。即 u = https://md-api.doocs.org，l = ia 恒 return !!na = true，d = Y(`account_token`) 解析出的键名。

因为开关恒真，md-file 里的守卫永远不会触发：

~~~js
// md-file-Bduk5eaL.js:2  (byte ~1100)
function _(){return!!l()}
async function x(e){if(!_())throw Error(`默认图床需要配置 md-api 上传服务`);return await b(e,await n.get(d)||void 0)}
~~~

### 1.3 默认图床的请求本体

~~~js
// md-file-Bduk5eaL.js:2  (byte 2031)
function b(e,t){let n=new FormData;n.append(`file`,e,y(e));let r={};
t&&(r.Authorization=`Bearer ${t}`);
let i=await fetch(`${u}/upload`,{method:`POST`,headers:r,body:n});
if(!i.ok){let e=i.statusText,t;try{t=await i.json(),typeof t.message==`string`?e=t.message:typeof t.error==`string`&&(e=t.error)}catch{}throw new g(i.status,e,t)}
let a=await i.json();if(!a.url)throw new g(i.status,`upload_failed`);return a.url}
~~~

- 方法 POST、multipart/form-data、字段名 file、响应必须含 url
- 只有存在 account_token 时才带 Authorization: Bearer ...，而**带自定义头 ⇒ 必然触发 OPTIONS 预检**，预检失败同样表现为 Failed to fetch
- 路径拼接就是 常量+/upload，**没有 base 覆盖、没有环境判断、没有相对路径分支**

---

## 2. 完整调用链：paste → 最终 POST

### 2.1 粘贴入口（CodeMirror domEventHandlers）

~~~js
// md-index-nXWNnmVW.js:756  (byte 193605)
s.domEventHandlers({paste:je()})
~~~

~~~js
// md-index-nXWNnmVW.js:756  (byte 192047)  je() 原文（节选）
function je(){return(e,t)=>{
  if(e.clipboardData?.items&&[...e.clipboardData.items].some(e=>e.kind===`file`))
    return ge.value||Promise.all(Array.from(e.clipboardData.items,e=>e.getAsFile())
      .filter(e=>e!=null).map(async e=>await Ce(e)?e:null))
      .then(e=>{let t=e.filter(e=>e!=null);t.length!==0&&(async()=>{for(let e of t)await Ee(e)})()}),!0;
  let n=e.clipboardData?.getData(`text/plain`);if(n){/* 仅当文本内含图片链接且 enableImageReupload 开启时走「链接转存」 */}
  return!1}}
~~~

- **二进制文件分支不受任何开关约束**，一律进入上传；文本/链接分支才受 enableImageReupload（默认 false）控制。
- ge.value 是「上传中」互斥锁，防止并发重复上传。

### 2.2 上传前校验 + 顺手写盘（关键副作用）

~~~js
// md-index-nXWNnmVW.js:756  (byte 189986)
async function Ce(e){let t=Yn(e);                       // Yn = 格式/体积白名单
  if(!t.ok)return Q.error(t.msg),!1;
  let n=await X.get(`imgHost`)||`default`;
  await X.set(`imgHost`,n);                             // ← 无配置时把 default 永久写进存储
  let r=await X.get(`${n}Config`);
  return n==='default'||r?!0:(Q.error(`请先配置 ${n} 图床参数`),ue(!0),!1)}
~~~

### 2.3 真正上传

~~~js
// md-index-nXWNnmVW.js:756  (byte 190493)
async function Ee(e,t,n){try{ge.value=!0;
  await X.get(`useCompression`)==='true'&&(e=await Te(e));   // 可选浏览器端压缩
  let r=await br(e),      // br: FileReader → base64
      i=await Wd(r,e);    // Wd: 懒加载 md-file 的 fileUpload(base64, File)
  if(t?t(i,r):we(i),n)return we(i);
}catch(e){Q.error(e.message),t&&t('','')}                    // ← 原文直出：Failed to fetch 的来源
finally{ge.value=!1}}
~~~

~~~js
// md-index-nXWNnmVW.js:756  (byte 184126)
async function Wd(e,t){let{fileUpload:n}=await g(async()=>{
  let{fileUpload:e}=await import(`./md-file-Bduk5eaL.js`);return{fileUpload:e}},...);return n(e,t)}
~~~

### 2.4 分发：唯一的目标决策点

~~~js
// md-file-Bduk5eaL.js:6  (byte 12080)
async function G(e,t){let r=await n.get(`imgHost`);
switch(r||await n.set(`imgHost`,`default`),r){
  case`aliOSS`:return N(t); case`minio`:return F(t); case`s3`:return L(t);
  case`txCOS`:return P(t);  case`qiniu`:return M(t); case`github`:return k(e,t.name);
  case`mp`:return z(t);     case`r2`:return B(t);    case`upyun`:return V(t);
  case`telegram`:return H(t); case`cloudinary`:return U(t); case`formCustom`:return W(e,t);
  default:return O(e,t)}}   // O → x → b → POST https://md-api.doocs.org/upload
export{G as fileUpload}
~~~

> 注意：switch 里**没有字符串 case `default`**，因此 default / 空串 / 任何未知值（例如旧版的 gitee）都落到末尾 default 分支 = doocs 云 API。**配置写错不会报错，只会静默打到外网。**

---

## 3. 存储层真相：IndexedDB 为主，localStorage 为降级

~~~js
// md-storage-Ci4t-4Rj.js:882 (byte 29671)
var f=`MD`;                      // 键前缀
function y(e){return`${f}__${e}`}
var xe=`doocs-md`,                // IndexedDB 名
    b=`documents`,x=`settings`,S=`secrets`,C=`cache`,w=`meta`;
~~~

~~~js
// md-storage-Ci4t-4Rj.js:882 (byte 30608)  键 → 对象仓库 的映射
function D(e){return Te.some(t=>e.endsWith(t))?!0:Ee.some(t=>e.startsWith(t))}  // Te=['Config']；Ee=openai_key_/*
function O(e){return De.has(e)?!0:Oe.some(t=>e.startsWith(t))}                 // De={uploaded_image_map,...}
function k(e){return D(e)?S:O(e)?C:x}                                          // secrets / cache / settings
~~~

- **数据库**：doocs-md；**仓库**：documents / settings / secrets / cache / meta
- **映射规则**：任何以 Config 结尾的键 → secrets；uploaded_image_map 与 AI 相关键 → cache；其余（含 imgHost、useCompression）→ settings
- **初始化**：先开 IndexedDB；成功后把 localStorage 里遗留的旧键**全量迁移**进 KV 并打标 storage_migrated_v1；只有开库失败才 console.warn 并退化为 localStorage 引擎（类 U：getSync/set 直通 localStorage）。
- **推论**：旧版写在 localStorage 的 imgHost 会被迁进 IndexedDB，之后 localStorage 的同名字面量**不再被读取**。所以「看 localStorage 是空的」不能证明「没有配置」；反过来也可能存在「localStorage 有旧值、实际生效值在 IndexedDB」的错位。

---

## 4. 参与目标推导的键清单（精确 key 名）

> 明确否证：全树 grep picBed / selectedPicBed（忽略大小写）**零命中**。本项目不存在 picBeds / selectedPicBed 这类键，任务书里的这两个名字不适用。

| KV key（精确名） | 仓库 | 默认值 | 作用 |
|---|---|---|---|
| imgHost | settings | 无 → 读取时回落 `default`，并立即写回 | **唯一的图床选择输入**（别名：图床 = 上传目标） |
| useCompression | settings | false | 上传前浏览器端压缩 |
| enableImageReupload | settings | false | 粘贴「markdown 图片链接」时是否转存到图床 |
| uploaded_image_map | cache | {} | **内容哈希 → 已上传 URL 缓存**；同一张图重复粘贴不再发请求 |
| account_token（经 Y() 加前缀，即 MD__account_token） | secrets | 无 | 默认图床的 Authorization: Bearer |
| githubConfig | secrets | 空 | {repo,branch,accessToken,useCDN} |
| aliOSSConfig / txCOSConfig / s3Config / minioConfig / r2Config | secrets | 空 | S3 系直传参数 |
| qiniuConfig / upyunConfig / telegramConfig / cloudinaryConfig / mpConfig | secrets | 空 | 各图床参数 |
| formCustomConfig | secrets（同时在 settings 白名单内） | 内置示例代码 | 自定义上传脚本（Function 动态执行） |

图片校验器原文（md-utils-CDPP0x0m.js:4 @1257）：

~~~js
function s(e){return/\.(?:gif|pjp|jfif|jpe|pjpeg|jpe?g|png|webp)$/i.test(e.name)
  ?e.size>10*1024*1024?{ok:!1,msg:`由于公众号限制，图片大小不能超过 10M`}:{ok:!0,msg:''}
  :{ok:!1,msg:`请上传 GIF/JPG/JPEG/PNG/WEBP 格式的图片`}}
~~~

**白名单里没有 svg**，且判定依据是文件名后缀（e.name）。macOS 从浏览器/访达复制 SVG 时，剪贴板往往提供的是 PNG 位图（文件名为 image.png），所以真正被上传的通常已经是位图，SVG 那条更像是「格式提示」而非 Failed to fetch。

---

## 5. 决策表：配置状态 → 贴图实际请求的完整 URL

### 5.1 主表（imgHost 的 13 个取值）

| imgHost 取值 | 分发函数 | 实际请求 URL | 方法 / 认证 | 目标性质 |
|---|---|---|---|---|
| 缺失 / 空串 / `default` / 任何未知值 | O→x→b | **https://md-api.doocs.org/upload** | POST multipart，可选 Bearer MD__account_token | **外网 doocs 云** |
| `formCustom`（沿用内置模板） | W | **${window.location.origin}/upload** → 例：http://100.127.120.38:9090/upload | POST multipart，无认证 | **本机 9090，origin 根，无 /md/ 前缀** |
| `formCustom`（用户自定义脚本） | W | 脚本里写什么就发什么（Function 动态执行，可访问 util.axios / S3 / qiniu） | 任意 | 任意 |
| `github` | k | PUT https://api.github.com/repos/{username}/{repo}/contents/{getDir()}/{getDateFilename()} | PUT，Authorization: token {accessToken} | 外网 |
| `aliOSS` | N | 预签名 PUT https://{region}.aliyuncs.com （S3 客户端 endpoint），返回 https://{bucket}.{region}.aliyuncs.com/{key} 或 cdnHost | PUT 预签名（300s） | 外网 |
| `txCOS` | P | 预签名 PUT https://cos.{region}.myqcloud.com | PUT 预签名 | 外网 |
| `s3` | L | 预签名 PUT {endpoint}（无 endpoint 时 https://{bucket}.s3.{region}.amazonaws.com） | PUT 预签名 | 外网 / 自建 |
| `minio` | F | 预签名 PUT {http|https}://{endpoint}[:port] （forcePathStyle:true） | PUT 预签名 | 自建 |
| `r2` | B | 预签名 PUT https://{accountId}.r2.cloudflarestorage.com | PUT 预签名 | 外网 |
| `upyun` | V | PUT https://v0.api.upyun.com/{bucket}/{path}/{filename} | PUT，Authorization: UPYUN op:sign | 外网 |
| `telegram` | H | POST https://api.telegram.org/bot{token}/sendPhoto（再 GET getFile） | POST | 外网 |
| `cloudinary` | U | POST https://api.cloudinary.com/v1_1/{cloudName}/image/upload | POST multipart | 外网 |
| `mp`（公众号素材库） | z | POST https://api.weixin.qq.com/cgi-bin/material/add_material?access_token=…&type=image（<1MB 且 jpeg/png 时改用 media/uploadimg）；配 proxyOrigin 则整段替换域名 | POST | 外网 |
| `qiniu` | M | 由 qiniu-js SDK 依 region 决定上传域名（4 步直传），返回 {domain}/{key} | SDK | 外网 |

内置 formCustom 默认模板原文（md-UploadImgDialog-9O_yrVrJ.js:5 @1661）：

~~~js
util.axios.post(`${window.location.origin}/upload`, param, {
  headers: { 'Content-Type': 'multipart/form-data' }
}).then(res => { okCb(res.url) }).catch(err => { errCb(err) })
~~~

> 注意 `${window.location.origin}` 在**模块初始化时**求值并写进表单默认值：只要用户在某个 origin 下打开过页面并保存过模板，模板里就固化了那个 origin。若曾用 http://localhost:9090/md/ 打开并保存，之后换到 http://100.127.120.38:9090/md/ 而模板未重新生成，就会 POST 到 localhost → 在另一台机器上必然是 Failed to fetch。**这是「本地上传打不通」的第二候选根因，且与「服务端全绿」完全兼容。**

图床下拉选项全集（md-UploadImgDialog-9O_yrVrJ.js:12 @8594）：default / github / aliOSS / txCOS / qiniu / minio / s3 / mp / r2 / upyun / telegram / cloudinary / formCustom。当前构建**已无 gitee**。

### 5.2 「本地上传」到底有没有独立目标？（问题 2 的直接回答）

**没有。** 证据：

1. 产物树全量扫描（.js/.html/.css）中 `md/upload` 命中 **0**；`8800`、`127.0.0.1`、`localhost`、`:9090` 在 index chunk 与 md-file chunk 里均无与上传相关的命中。
2. 「本地图片上传」对话框（md-LocalImageUploadDialog-BtEJY_Gx.js）自身不含任何 URL，它从 store 取 `{upload:B}` 使用统一上传器：

~~~js
// md-LocalImageUploadDialog-BtEJY_Gx.js:2 (byte 1120)
z=ee({__name:`LocalImageUploadDialog`,setup(ee){let z=ne(),{upload:B}=oe(),...
~~~

3. 该 upload 就是 md-index 的 Kd() 组合式函数（md-index-nXWNnmVW.js:756 @185432），最终仍走 Wd → fileUpload → imgHost 分支：

~~~js
var Gd=`uploaded_image_map`;function Kd(){...return{upload:async o=>{
  e.value=!0;let e;e=typeof o==='string'?await a(o):o;      // 字符串=远端图片URL，否则=File
  let t=await i(e),s=await n();if(s[t])return s[t];        // 命中内容哈希缓存则直接复用
  let c=await Wd(await br(e),e);return c&&await r(t,c),c
}catch(e){... t.value===`Failed to fetch`||t.name===`TypeError`?`跨域请求失败：目标图片禁止了跨域访问，且代理服务也无法获取。`:`图片下载失败: ${t.message}` ...}}}
~~~

结论：**这个构建里不存在 md-cli 式的 /md/upload 或 :8800 上传目标**；「本地」只是文件来源不同，目标仍由 imgHost 决定。

### 5.3 失败文案反查表（判断用户落到哪条链路）

| 用户看到的文案 | 出处 | 含义 |
|---|---|---|
| **Failed to fetch**（英文，原样） | Ee() catch → Q.error(e.message)（md-index-nXWNnmVW.js:756 @190493） | fetch 网络层 reject：DNS/连接拒绝/不可达/预检失败。**只有粘贴路径会原样吐英文** |
| 跨域请求失败：目标图片禁止了跨域访问，且代理服务也无法获取。 | Kd().upload 的错误映射（@185432） | 同样源自 Failed to fetch/TypeError，但被翻译成中文。出现它说明走的是「上传对话框 / 链接转存」而非粘贴 |
| 上传失败 / 服务端 message | UploadApiError（非 2xx） | 已到达服务器，状态码不对 |
| 请先配置 X 图床参数 | Ce() 或对话框校验 | imgHost 指向的床没有对应 {bed}Config |
| 请上传 GIF/JPG/JPEG/PNG/WEBP 格式的图片 | Yn() 白名单 | **svg/avif/bmp 在这里就被拒，不会发请求** |
| 由于公众号限制，图片大小不能超过 10M | Yn() 体积检查 | >10MB |

**关键推论**：用户明确看到英文 Failed to fetch ⇒ 走的是 `paste → Ce → Ee → Wd → fileUpload` 二进制分支，且失败发生在 fetch 的网络层，即**目标主机不可达或预检失败**；同时排除了「svg 被格式白名单拦下」这一解释（那条给的是中文提示）。若用户对 svg 也报 Failed to fetch，说明其浏览器把 SVG 以 image.png 形式放进了剪贴板（macOS 常见），或用户记混了两次操作。

---

## 6. 与「服务端已修好」这一前提的冲突（必须复核）

本任务前提是「nginx 9090 的 /md/upload 与 /upload 已修复并验证 POST/OPTIONS 全 CORS 头 200」。静态检查**与该前提冲突**，证据如下（均为只读检查，未做网络请求）：

1. `grep -rn upload /opt/homebrew/etc/nginx/` → **零命中**。整个 nginx 配置树（含 servers/doocs-md.conf，mtime 2026-12-10 09:16）里没有任何 upload 相关 location、proxy_pass 或 CORS 头。
2. doocs-md.conf 的 location 全集只有：`/md/`（alias + try_files）、`= /md/sync.html`、`= /md/push_bridge.json`、`= /sync.html`、`= /push_bridge.json`、`^~ /images/`（唯一带 CORS 的，且方法限定 GET/HEAD/OPTIONS、来源限定 https://mp.weixin.qq.com）、`/`（try_files）。
3. 因此对 9090 发起 `POST /upload`：不匹配任何专门 location，落入 `location /` → try_files 找不到 upload 实体 → 返回 404/405 静态错误页，**不可能 200，也不会带任何 CORS 头**；`POST /md/upload` 同理（alias 目录下无 upload 文件）。
4. 端口归属：9090 = nginx；8800 = Docker 进程（md-cli 一类的容器服务）。nginx **没有** proxy_pass 到 8800，所以「8800 后端 200」无法透过 9090 生效。

→ 合理解释：此前「200 + 全 CORS 头」的验证很可能打的是 **8800 容器**（或某个临时 mock），而不是 9090 的 nginx；也可能是配置文件被改后又回滚（servers 目录下另存过 doocs-md.conf.before）。**这一条若不先澄清，「服务端已修好」就是假前提。**

建议的复核命令（只读，不动配置）：

~~~
nginx -T | grep -n "upload\|proxy_pass"     # 打印最终生效配置，确认无 upload location
curl -i -X OPTIONS http://127.0.0.1:9090/upload -H 'Origin: http://100.127.120.38:9090' -H 'Access-Control-Request-Method: POST'
curl -i -X POST http://127.0.0.1:9090/upload -F file=@/tmp/x.png
~~~

---

## 7. 定性步骤（在那台 Mac 的浏览器里做，一次就能锁定根因）

1. **F12 → Network**，粘贴一张 jpg/png，看失败请求的 Request URL：
   - `https://md-api.doocs.org/upload` → 命中主假设（默认云图床在 Tailnet 环境不可达）。
   - `http://localhost:9090/upload` 或其它旧 origin → imgHost=formCustom 且模板 origin 是旧的（把另一个 host 写死了），在这台机器上必然失败。
   - `https://api.github.com/...` / `*.aliyuncs.com` / `*.myqcloud.com` / `*.r2.cloudflarestorage.com` → 对应图床的凭证或 CORS 问题。
   - **Network 里压根没有请求**且提示「请上传 GIF/JPG…」→ SVG 被白名单拦下，与网络无关。
2. **Application → IndexedDB → doocs-md → settings → imgHost**（不是 localStorage！）。值就是当前生效图床。
   - 扩展排查：`secrets` 里看 `MD__account_token` / `*Config` 是否存在；`cache` 里看 `uploaded_image_map`（若命中缓存，会「看起来没发请求就出图」）。
3. Console 里跑 `indexedDB.databases()` 确认库与 origin 属于 `http://100.127.120.38:9090`；换 origin（localhost 与 IP 不同源）会看到**另一份独立的配置**——这是「在我机器上好好的」的经典来源。

---

## 8. 修复选项（按侵入性递增，供决策，不在本任务执行）

| 方案 | 做法 | 代价/风险 |
|---|---|---|
| A. 只改运行时配置 | 图床切到「自定义代码」，把模板第一条 util.axios.post 的 URL 换成 `http://100.127.120.38:9090/upload`（绝对地址；**不要**写 /md/upload，除非 nginx 真有该 location——当前没有） | 每台机器/每个 origin 各配一次；仍须先在 nginx 里真正实现 /upload（见第 6 节） |
| B. 让默认图床可达 | 修好到 https://md-api.doocs.org 的出网 + account_token | Tailscale-only 网络下不成立，且受外部 CORS 支配 |
| C. 在 9090 实现与 doocs 云同契约的上传端点 | `POST /upload`：multipart 字段 file → 落盘到 /images/ → 返回 {url}；并补 OPTIONS 预检（Allow-Origin 反射 + Allow-Headers * + Allow-Private-Network） | 需写 nginx location + 后端；不动前端，但要把 8 个云图床常量的默认分支改成指向它才省事 |
| D. 重新构建前端 | 把源码常量（本产物里的 na / 旧产物里的 Hs）改成同源相对路径，或改成可注入配置 | 需源码+构建；直接改常量违反「无硬编码」原则，建议做成构建期配置注入 |

> 关键提醒：**方案 C 只解决「有个能 200 的端点」，不解决「前端默认不打这里」**。当前默认 imgHost=default 永远走 https://md-api.doocs.org，所以要真正离线可用，必须同时做 A（改配置）或 D（改默认目标）。

---

## 9. 原文索引（复核用）

| 文件:行 (byte) | 内容 |
|---|---|
| md-index-nXWNnmVW.js:2 (13212) | na=`https://md-api.doocs.org`.replace(/\/$/,'')，ra=`account_token`，function ia(){return!!na} |
| md-index-nXWNnmVW.js:756 (192047) | function je(){...} 粘贴处理器（文件分支 + 文本链接转存分支） |
| md-index-nXWNnmVW.js:756 (193605) | s.domEventHandlers({paste:je()}) |
| md-index-nXWNnmVW.js:756 (189986) | async function Ce(e)：白名单校验 + 把 imgHost 写死为 default |
| md-index-nXWNnmVW.js:756 (190493) | async function Ee(e,t,n)：压缩/转 base64/上传，catch 内 Q.error(e.message) |
| md-index-nXWNnmVW.js:756 (184394) | var Gd=`uploaded_image_map`；function Kd()（upload 组合式 + 错误翻译 + wsrv.nl 代理兜底） |
| md-index-nXWNnmVW.js:756 (185432) | Kd().upload 实现：缓存查表 → Wd(br(file), file) |
| md-file-Bduk5eaL.js:2 (2031) | function b(e,t)：fetch(`${u}/upload`,{method:`POST`...}) |
| md-file-Bduk5eaL.js:2 (~1100) | function _(){return!!l()}；async function x(e)：默认图床守卫 |
| md-file-Bduk5eaL.js:6 (12080) | function G(e,t)：switch(imgHost) 的 13 分支 + default→O |
| md-file-Bduk5eaL.js:6 (11618) | function W(e,t)：formCustom 用 Function 动态执行用户脚本 |
| md-utils-CDPP0x0m.js:4 (1257) | 图片格式/体积白名单（无 svg） |
| md-UploadImgDialog-9O_yrVrJ.js:5 (1661) | util.axios.post(`${window.location.origin}/upload`, ...) 内置模板 |
| md-UploadImgDialog-9O_yrVrJ.js:12 (8594 / 9002) | 图床下拉全集；T.reactive(`imgHost`,`default`) |
| md-storage-Ci4t-4Rj.js:882 (29671) | f=`MD`；function y(e){return `${f}__${e}`}；db `doocs-md` |
| md-storage-Ci4t-4Rj.js:882 (30608) | function k(e){return D(e)?S:O(e)?C:x} 键→仓库映射 |
| /opt/homebrew/etc/nginx/servers/doocs-md.conf:24-80 | location 全集；无 upload、无 proxy_pass |

---

## 10. 结论与未验证项

**结论（四问答案）**

1. **目标如何决定**：粘贴 → Ce() 读 KV `imgHost`（默认 `default` 并立即写回）→ Ee() → Wd() → md-file 的 fileUpload(G) switch 分派。**不存在 picBeds / selectedPicBed 这类键**（全树零命中）；参与决策的键只有 `imgHost`，其配套参数在 `${imgHost}Config`（写进 secrets 仓）。存储以 IndexedDB `doocs-md` 为主，localStorage 仅降级/迁移来源。
2. **「本地上传」目标**：本构建**没有**本地/md-cli 上传端点；唯一的同源目标是 formCustom 模板里的 `${window.location.origin}/upload` ——**绝对地址、origin 根、无 /md/ 前缀**，且该 origin 在模板生成时被固化。
3. **何时打到外网**：`imgHost` 为 default/空/未知值 → 必打 https://md-api.doocs.org/upload；显式选 github / aliOSS / txCOS / s3 / r2 / minio / upyun / qiniu / telegram / cloudinary / mp 时打对应云厂商域名。**只有 formCustom 才会打到本机**，且还要看模板里写的是什么。
4. **结论表**：见 5.1。

**未验证 / 风险声明**

- https://md-api.doocs.org 的 CORS 头未验证（不联网）；若其 ACAO 不含该 origin，即使网络通也会是 Failed to fetch（预检失败的报文形态完全一致）。
- 浏览器可能仍在跑旧 chunk（.js 被标 immutable 30d，但文件名带 hash，正常刷新会取新 HTML；若用户长期不硬刷新 index.html 则可能停留在旧构建——旧构建同样指向 md-api.doocs.org，结论不变）。
- 本报告只覆盖「剪贴板粘贴 / 拖拽 / 本地图片对话框」三条路径，它们都汇入 fileUpload(G)，决策表通用；AI 生图落盘、公众号同步等模块不在范围内。
- 第 6 节与任务前提冲突，请优先复现：若 nginx 确实无 /upload，则「服务端已修好」需重新定义到底修在哪一层。
