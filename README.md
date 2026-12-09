# 看图识地 · GeoLocator

<div align="center">

<a href="https://github.com/inkborne/photo-geolocator/releases/latest"><img alt="Latest Release" src="https://img.shields.io/github/v/release/inkborne/photo-geolocator?display_name=tag&label=release&style=flat-square"></a>
<a href="https://github.com/inkborne/photo-geolocator/actions/workflows/windows-checks.yml"><img alt="Windows Checks" src="https://github.com/inkborne/photo-geolocator/actions/workflows/windows-checks.yml/badge.svg?branch=main"></a>
<a href="LICENSE"><img alt="License: MIT" src="https://img.shields.io/github/license/inkborne/photo-geolocator?style=flat-square&color=16A34A"></a>

<br>

<img alt="Windows 10/11 x64" src="https://img.shields.io/badge/Windows-10%2F11_x64-0078D4?style=flat-square&logo=windows11&logoColor=white">
<img alt="Python 3.12" src="https://img.shields.io/badge/Python-3.12-3776AB?style=flat-square&logo=python&logoColor=white">
<img alt="Tkinter" src="https://img.shields.io/badge/GUI-Tkinter-3776AB?style=flat-square&logo=python&logoColor=white">
<img alt="DeepSeek Vision" src="https://img.shields.io/badge/Vision-DeepSeek_Flash-6F42C1?style=flat-square">
<img alt="RapidOCR" src="https://img.shields.io/badge/OCR-RapidOCR-5B21B6?style=flat-square">
<img alt="Playwright" src="https://img.shields.io/badge/automation-Playwright-2EAD33?style=flat-square&logo=playwright&logoColor=white">

<br>

<img alt="EXIF and GPS" src="https://img.shields.io/badge/evidence-EXIF_%2B_GPS-0F766E?style=flat-square">
<img alt="Four reverse-image search engines" src="https://img.shields.io/badge/reverse_search-4_engines-E11D48?style=flat-square">
<img alt="Satellite verification" src="https://img.shields.io/badge/verification-Satellite-0284C7?style=flat-square">
<img alt="Evidence chain" src="https://img.shields.io/badge/output-Evidence_Chain-7C3AED?style=flat-square">
<img alt="33 test modules" src="https://img.shields.io/badge/tests-33_modules-16A34A?style=flat-square">
<img alt="Portable folder" src="https://img.shields.io/badge/package-Portable_Folder-475569?style=flat-square">
<img alt="Local first" src="https://img.shields.io/badge/runtime-Local--First-0F766E?style=flat-square">
<a href="https://github.com/inkborne/photo-geolocator/commits/main"><img alt="Last commit" src="https://img.shields.io/github/last-commit/inkborne/photo-geolocator?style=flat-square&label=last%20commit"></a>
<a href="https://github.com/inkborne/photo-geolocator"><img alt="Repository size" src="https://img.shields.io/github/repo-size/inkborne/photo-geolocator?style=flat-square&label=repo"></a>

</div>

传一张照片，机器告诉你**这是哪拍的**：坐标、误差范围、卫星证据图和完整证据链，
一份报告全给出来。

> [!WARNING]
> **使用前必须阅读：[隐私、伦理与使用免责声明](DISCLAIMER.md)。**
> 照片定位可能暴露本人或他人的位置、住址、行程和身份信息。只能处理你有权处理的照片，
> 严禁用于跟踪、骚扰、人肉搜索、监视或侵犯隐私。定位结果是概率性推断，不可作为
> 法律、执法、新闻核验或人身安全决策的唯一证据。

[**下载 v1.0.0**](https://github.com/inkborne/photo-geolocator/releases/latest) ·
[完整免责声明](DISCLAIMER.md) ·
[已知限制](#已知限制) ·
[第三方许可](THIRD_PARTY_NOTICES.md)

> **English** — GeoLocator is a Windows desktop tool (Python + Tkinter) that answers *where was this photo taken?* It fuses EXIF GPS, OCR (vision model or offline RapidOCR), four reverse-image search engines, offline lookup tables and a satellite-verification pass, then reports a coordinate with an error radius and a full evidence chain. Ships as a single portable folder, no install needed. Honest about its limits — it says what it cannot verify instead of guessing. MIT licensed.

![主窗口](docs/screenshots/main-window.png)
![取证摘要与 EXIF](docs/screenshots/evidence-exif.png)

（打包后 exe 真实运行截图。）

---

## 功能亮点

- **GPS 短路** — 照片带 EXIF GPS 时直接给坐标与误差圈，置信度 98%，不绕远路。
- **四家反搜轮流合并** — 百度 / 搜狗 / 360 / 必应。默认只跑一家省时间（百度优先，没结果退必应）；「火力全开」四家全跑、来源按引擎轮流合并，每家的视角都留得下。
- **卫星回验** — 把候选点的卫星图抓下来与原图并排交给视觉模型打分，地形、水系、路网对不上的候选压权重。这是流程里唯一一次「回头看」；没跑过就如实写「未执行」，不假装验证过。
- **多级降级** — 连写地名逐级降级再查（「北京颐和园佛香阁」→「佛香阁」）；模型读不出字回退本地 RapidOCR；必应不可用立刻返回不拖时间；HTTPS 被本机拦截就跳过反搜、只做本地取证并说明怎么办。
- **证据链报告** — 每次运行生成独立目录：`report.json` + `evidence.txt`，含 EXIF、OCR 逐行（带位置标签）、相似图来源与标题、查表命中、卫星回验打分、两轮 LLM 输出、所有错误，一项不落。
- **读字默认走模型** — `deepseek-flash` 直接看图抄字，远景店招也能读全；隐私敏感可切纯本地 RapidOCR（ONNX，不联网）。

两轮推理的分工：第一轮从 OCR + 识图 + 查表里抽线索，本地查表与地理编码校验，卫星回验压权重，第二轮带分数出分级置信度和证据链。给不出点时程序会明说「只能定到哪一级 + 还缺什么信息」。

---

## 快速开始

### 方式一：下载 exe（不用装 Python）

1. 从 [Releases](https://github.com/inkborne/photo-geolocator/releases/latest) 下载压缩包，解压后双击 `GeoLocator\GeoLocator.exe`（onedir，约 335 MB，Windows 10/11，已处理高 DPI 缩放）。
   - 也可以把图片直接拖到 exe 图标上，或用「打开方式」选它，程序自动载入并开始定位。
2. 点「设置」→ 填 DeepSeek API Key（`sk-` 开头，在 <https://platform.deepseek.com> 申请；Base URL 默认 `https://api.deepseek.com`）。
3. 点「选择图片…」→ 选照片 → 点「开始定位」。

> Release 页暂未提供打包产物时，可按方式二从源码运行，或按「开发与测试」里的命令自行打包。

Key 存在 exe 旁边的 `data\config.json`，纯本地，不外传。**要把程序发给别人之前，记得先删掉这个文件里的 Key。** 更安全的做法是用环境变量 `DEEPSEEK_API_KEY` 注入（程序启动自动读取，不落盘）。

运行中随时可以点「停止」；直接关窗口会先问一句。出错会弹窗并写入 `data\GeoLocator.log`，不会闪退无提示。

### 方式二：源码运行

```bash
# 1. 建虚拟环境并装依赖（已配清华镜像）
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple

# 2. 跑界面
.venv\Scripts\python.exe run.py
```

密钥两种给法：环境变量 `DEEPSEEK_API_KEY`（推荐），或把 `config.example.json` 复制为 `data/config.json` 后在 GUI「设置」里填。
**`data/` 目录含明文密钥且整体被 `.gitignore` 忽略，千万别把它加进提交。**

### 命令行自检

```bat
GeoLocator.exe --version
GeoLocator.exe --selftest "C:\path\to\photo.jpg"
GeoLocator.exe --selftest "C:\path\to\photo.jpg" --no-rev   :: 跳过反向搜图
GeoLocator.exe "C:\path\to\photo.jpg"                       :: 开界面并自动定位这张图
```

`--selftest` 会跑一遍完整流程，结果写进 `data\selftest.txt`，退出码 0 = 无错误。

---

## 精度预期（诚实的量级）

| 条件 | 能做到 |
|---|---|
| 照片带 EXIF GPS | 直接给坐标，误差 = 拍摄点，置信度 98% |
| 反搜能命中（国内景点/街景） | 建筑级，配 photon 查坐标可到具体建筑 |
| 招牌/路牌/门牌能读出来 | 城市 / 区县级可靠，有完整地址可到街道 |
| 车牌可读（汉字+字母） | 锁定省份，配合区号可锁定城市 |
| 只有风景、没字、反搜也无相似图 | 只能到国家/地区级，且置信度低 |
| 读图模型 + 卫星回验 | 有机会从城市级收窄到街区级 |

实测（颐和园照片，无 EXIF、无 GPS、图上几乎没字）：升级前结论 `中国`（置信度 0.25），升级后 `北京颐和园佛香阁`（建筑级，置信度 0.85）。差别不在模型，而在**证据有没有被用完**——识图结果页里的地名、连写地名的逐级降级，现在都会进证据。

置信度是模型自评 + 查表校验的合成结果，**不是**统计意义上的概率。

---

## 已知限制

**联网与网络环境**

1. **要联网**：定位推理需要 DeepSeek API，离线只能读 EXIF 和 OCR。
2. **必应视觉搜索只在境外网络下可用**（中国区把图像上传入口下线了），需在设置里填代理才生效；不可用时约 1 秒立刻返回，不拖慢整次运行。
3. **Google 卫星瓦片国内不可达**，证据图固定走 Esri World Imagery；街景验证这一环没有做。
4. **没有 OSM Overpass**（国内镜像全部超时），不做「按设施类型扫描城区」。
5. **HTTPS 可能被本机拦截**（杀软网页防护 / 公司网关 / 代理软件解密）。程序会把 certifi + Windows 证书库合成一份 CA 包，多数情况自动恢复；识别到这类错误不再重试；一旦确认被拦就跳过反搜、只做本地取证。仍不行就把拦截软件的根证书导出成 `.pem`，填到「设置 → 通用 → 根证书」（也接受装着若干 `.pem` 的目录）。

**精度与方法**

6. **反向搜图默认只开一家**（百度，需本机 Chrome 或 Edge）；可选「只用搜狗」（纯 HTTP，约 3 秒）或「只用 360」，或打开**火力全开**（四家全跑、来源轮流合并，多花 20~40 秒）。
7. **单次运行 40~120 秒**：百度识图（真实浏览器）最慢，模型读字次之（约 3 秒）；可在设置里关掉反搜提速。
8. **photon 有同名异地**：以「西湖断桥」为例可能先返回天津的「西湖道桥」。程序用返回名与查询串做包含校验挡掉一部分，但同名地点无法自动区分——定位到「某市某区」后请点地图按钮人工确认一眼。
9. **卫星回验跟着读图模型走**：没有可用端点时跳过，报告写明「未执行」。照片是室内/特写/夜景时没有可比的地理背景，回验给 0.5 中性分；模型若一边说「无法比对」一边给高分，代码会把分数压回 0.5。
10. onedir 打包，双击到窗口出现约 2 秒（没有解包过程），体积约 335 MB。

**隐私与密钥**

11. **API Key 明文存在 `data\config.json`**（DeepSeek / 高德 / 百度 / 视觉端点四个），只靠用户目录的访问权限保护：别发给别人、别放进网盘同步目录。推荐用环境变量 `DEEPSEEK_API_KEY` 注入。配置写入是原子替换，坏配置自动备份成 `config.json.bak`，但**备份里同样是明文**。

---

## 开发与测试

```bash
# 本地体检（依赖、语法、关键链路）
.venv\Scripts\python.exe run_checks.py

# 全量自断言测试（33 个测试模块）
.venv\Scripts\python.exe run_checks.py
```

### 重新打包

```bat
.venv\Scripts\python.exe -m PyInstaller --noconfirm GeoLocator.spec
```

> 不要用 `.venv\Scripts\pyinstaller.exe`——这个虚拟环境里的入口脚本是 uv 生成的 trampoline，直接调用会报 `failed to canonicalize script path`，用 `-m PyInstaller` 才稳。

产出固定为 `dist\GeoLocator\`，覆盖式重建。**打包会清空 `dist\GeoLocator\data\`**，调试用的 `config.json`（里面存着 Key）需要重新生成或提前备份。依赖镜像已配好（清华源）；想减体积可继续在 `GeoLocator.spec` 的 `_DROP` 里剔无用 DLL。

**发布 zip 请用仓库里的 `发布打包.bat`**：它先把 `dist\GeoLocator\data\`（明文 API Key 与跑图记录）移到 `dist\_本机运行数据_勿上传\` 再压缩，最后复检 zip 里确实没有 `data\config.json`。exe 每次运行都会重建 `data\`，手打 zip 忘了清它就是最快的泄密方式。

打完包怎么验：

```bat
dist\GeoLocator\GeoLocator.exe --version
dist\GeoLocator\GeoLocator.exe --selftest data\fixtures\gugong.jpg
```

`--version` 能打出版本号 = 启动链路没问题；`--selftest` 退出码 0 且 `data\selftest.txt` 里 `errors: []` = OCR、识图、查表、瓦片全通。更彻底的验证是把整个 `dist\GeoLocator` 文件夹复制到别的位置再跑一遍，确认不依赖源码目录。

---

## 目录结构

```
看图识地\
├── dist\GeoLocator\          ← 交付物，整个文件夹拷走就能用
│   ├── GeoLocator.exe
│   ├── _internal\            （Python 运行时、OCR 模型、playwright driver、assets）
│   └── data\                 （自动生成：config.json、runs\、selftest.txt）
├── app\                      ← 源码
│   ├── report.py             报告契约与读写收口（pipeline 写端 / ui 读端的单一事实来源）
│   ├── conclusion.py         结论组装：候选排名、改判细化、粗化降级、无模型兜底
│   ├── pipeline.py           编排：取证 → 推理 → 查表 → 地理编码 → 回验 → 终判 → 证据图
│   ├── config.py             配置（原子写/坏配置备份）、Chrome 探测、目录多级回退
│   ├── llm.py                DeepSeek 客户端（JSON 模式、重试、可取消的流式请求）
│   ├── ocrvision.py          模型读字（默认通道，deepseek-flash）+ 回退判定
│   ├── ocr.py                RapidOCR 封装（本地兜底）
│   ├── imaging.py            EXIF/GPS、边缘裁切、拼图、Esri 卫星证据图
│   ├── revsearch.py          四家反搜：百度/必应/360（playwright）+ 搜狗（纯 HTTP）+ 编排
│   ├── geoctx.py             地理编码上下文（高德/百度/photon 降级链、距离、地图链接）
│   ├── geomap.py             高德/百度地理编码与逆地址、坐标系转换
│   ├── verify.py             候选卫星图回验：抓图 → 对比图 → 视觉模型打分
│   ├── netsafe.py            TLS 证书合并 / 拦截识别 / 自签证书抓取
│   ├── tables.py             离线查表（车牌/区号/国际区号/行驶方向/疑似地名）
│   ├── coords.py             坐标格式解析（水印坐标等）
│   └── ui.py / dnd.py        Tkinter 界面 / 窗口拖拽
├── assets\                   ← 查表数据（来自 geo-sleuth，MIT）+ 程序图标
├── data\fixtures\            ← 测试样图（随仓库提交；其余 data\ 运行数据已被 .gitignore）
├── docs\screenshots\         ← README 截图
├── tests\                    ← 33 个自断言测试模块，由 run_checks 统一执行
├── run.py                    入口（GUI / 带图启动 / --selftest / --version）
├── run_checks.py             本机体检：跑全部 test_* 并写 体检输出.txt
├── GeoLocator.spec           PyInstaller 配置
├── version_info.txt          exe 版本资源（属性页显示的版本/名称）
├── requirements.txt
└── THIRD_PARTY_NOTICES.md    第三方组件、地图数据和查表数据许可说明
```

---

## 致谢与许可

- 定位方法论与查表数据来自 [Oldcircle/geo-sleuth](https://github.com/Oldcircle/geo-sleuth)（MIT）
- 卫星影像 © Esri / Maxar，地理编码 © photon / OpenStreetMap contributors
- 构建与运行依赖：[PyInstaller](https://pyinstaller.org/)、[Playwright](https://playwright.dev/)、[RapidOCR](https://github.com/RapidAI/RapidOCR) 等，完整列表见 `requirements.txt`
- 本程序为本地工具，定位结果请自行复核

本项目以 **MIT 许可证**发布，见 [LICENSE](./LICENSE)。
（上游 [geo-sleuth](https://github.com/Oldcircle/geo-sleuth) 同为 MIT，完整许可见
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。）
