# GeoLocator 隐私、伦理与使用免责声明

更新日期：2026-12-06  
适用版本：v1.0.0 及之后版本

> 本文件不是法律意见。涉及隐私、新闻调查、执法、商业使用或其他高风险场景时，请咨询具备相应资质的专业人士。

## 1. 无关联声明

GeoLocator 是独立开源工具，与 DeepSeek、百度、搜狗、必应、360、高德、Esri、Maxar、
OpenStreetMap、photon、RapidOCR、Playwright、任何学校、雇主或政府机构均不存在隶属、
代理、授权、合作或背书关系。

第三方名称、商标、地图瓦片、搜索结果和模型输出归各自权利人所有。

## 2. 仅处理你有权处理的照片

你只能使用自己拍摄、已获得明确授权或依法允许处理的照片。不得上传、分析或传播：

- 未经同意获取的他人私密照片；
- 身份证件、住址、车牌、门牌、票据等个人敏感信息；
- 受保密义务、合同、版权或访问控制限制的照片和内容；
- 涉及未成年人、医疗、金融、政务或其他高风险隐私的数据；
- 违法获取、窃取、泄露或用于骚扰的材料。

## 3. 禁止用途

不得将本工具用于：

- 跟踪、监视、骚扰、威胁、报复或定位他人；
- 人肉搜索、开盒、doxxing 或公开他人住址和行程；
- 规避访问控制、身份验证、隐私保护或平台限制；
- 入侵、诈骗、敲诈、身份冒充或其他违法活动；
- 对个人进行未经授权的持续监控；
- 将概率性推断冒充为确定事实、官方结论或司法证据；
- 任何违反当地法律、平台协议或职业伦理的行为。

本条为风险提示和用户责任声明，不构成对 MIT License 已授予权利的限制；代码授权以
`LICENSE` 为准。

## 4. 结果准确性

GeoLocator 的输出是自动化推断，不是实测、测绘或司法鉴定。EXIF、OCR、反向搜图、
AI 模型、地理编码、离线查表和卫星回验均可能出错，包括：

- 伪造或缺失的 EXIF；
- OCR 误读、同名地点和相似建筑；
- 反向搜图错误匹配、过时页面或无关缩略图；
- AI 幻觉、置信度虚高和解释错误；
- 查表数据过时；
- 坐标系、地图偏移和卫星图分辨率误差；
- 模型端点、代理或第三方接口返回异常。

置信度不是统计概率。坐标、误差半径和证据链不得作为法律、执法、新闻发布、救援、
人身安全或财产决策的唯一依据。

## 5. 第三方服务与隐私

启用联网功能后，照片、裁剪图、OCR 文本、地名、候选坐标和证据摘要可能发送给：

- DeepSeek 或用户配置的 OpenAI 兼容视觉端点；
- 百度、搜狗、360、必应等反向图片搜索服务；
- 高德、百度、photon 等地理编码服务；
- Esri/Maxar 卫星瓦片服务；
- 用户设置的代理服务器。

请自行阅读并遵守各服务的隐私政策、服务协议、收费规则和数据处理条款。项目贡献者
无法控制第三方的数据留存、跨境传输、内容审核、可用性或安全事件。

离线 OCR 可减少图片上传，但 EXIF、地图、模型和反向搜索是否联网取决于你的配置。

## 6. API Key 与本地数据

配置中的 DeepSeek、高德、百度、视觉端点和代理凭据可能以明文保存在本地
`data/config.json`，备份文件中也可能保留明文。你应：

- 优先使用 `DEEPSEEK_API_KEY` 等环境变量；
- 使用独立、限额、可随时吊销的 Key；
- 不把 `data/`、配置、日志、运行记录或浏览器 Profile 上传到公开仓库；
- 不在共享电脑、公共目录或同步网盘中保存含 Key 的配置；
- 在发送程序或截图前清理密钥和个人信息。

项目贡献者无法保证你的设备、账户、代理、云同步或第三方服务不被未经授权访问。

## 7. 地图、图像与内容权利

卫星影像、地图瓦片、搜索结果、缩略图和第三方网页内容归各自权利人所有。用户必须
自行确认缓存、截图、转载、发布或商业使用这些内容是否获得许可。

不得利用本工具绕过版权保护、批量抓取受限制内容或违反网站 robots、服务协议和访问规则。

## 8. 无担保

在适用法律允许的最大范围内，本项目按“现状”和“现有”提供，不附带任何明示或默示担保，
包括但不限于准确性、完整性、适销性、特定用途适用性、不侵权、安全性、持续可用性
和无错误运行担保。

项目贡献者没有义务提供更新、修复、兼容性维护、数据恢复或技术支持。

## 9. 责任限制

在适用法律允许的最大范围内，项目贡献者不对因使用或无法使用本项目产生的任何直接、
间接、附带、特殊、惩罚性或后果性损失负责，包括但不限于：

- 位置暴露、隐私泄露、跟踪、骚扰或人身风险；
- 账号封禁、API 费用、数据删除或第三方服务中断；
- 错误定位、误判、名誉损害、财产损失或决策错误；
- 设备损坏、数据丢失、业务中断、利润损失；
- 使用第三方地图、图片、模型或搜索结果产生的权利纠纷。

不可依法排除的责任不受本条排除；责任限制仅在适用法律允许范围内生效。

## 10. 用户赔偿

在适用法律允许的最大范围内，用户同意因下列事项产生的索赔、损失、责任、罚款和费用
为项目贡献者进行抗辩、赔偿并使其免受损害：

- 用户违反本免责声明或适用法律；
- 用户侵犯他人隐私、肖像、名誉、版权或数据权益；
- 用户将结果用于骚扰、跟踪、歧视、诈骗或其他有害行为；
- 用户未经授权上传、处理或传播照片与第三方内容；
- 用户从非官方渠道获取或分发被篡改的版本。

## 11. 安全与第三方构建

请从官方仓库或官方 Release 获取程序，并自行校验版本和校验和。任何二次打包、
修改版或第三方下载站都可能植入恶意代码或替换配置。项目贡献者不对非官方版本负责。

## 12. 接受与生效

下载、安装、运行或继续使用本项目，即表示你已阅读、理解并同意本声明。如果你不同意，
请停止使用并删除本项目、运行数据和相关照片副本。

本声明可能随项目更新调整，新版本发布后生效。若任何条款被认定无效，其他条款仍应
在适用法律允许的最大范围内继续有效。

## English summary

GeoLocator is an independent open-source tool. Use it only on photos you own or are
authorized to process. Do not use it for stalking, harassment, doxxing,
unauthorized surveillance, privacy violations, or unlawful activity.

Geolocation results are probabilistic machine inferences, not verified facts or
legal evidence. EXIF, OCR, reverse-image search, AI models, geocoding, lookup
tables, and satellite verification can all be wrong. Confidence values are not
statistical probabilities.

Online features may upload images, OCR text, place names, coordinates, and
evidence to third-party services. API keys may be stored locally in plaintext.
Users are responsible for consent, privacy, platform terms, API costs, local
law, and safe handling of data.

The project is provided “AS IS” without warranties and with liability limited
to the maximum extent permitted by applicable law. The MIT License governs
copyright rights; this notice provides privacy, safety, and risk disclosures.
