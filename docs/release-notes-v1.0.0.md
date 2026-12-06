## 看图识地 · GeoLocator v1.0.0

Windows 10/11 便携版照片定位工具：融合 EXIF GPS、OCR、反向图片搜索、离线查表、
AI 推理、地理编码和卫星图回验，输出坐标、误差范围与完整证据链。

### 核心功能

- EXIF GPS 直接定位
- DeepSeek 视觉读字与离线 RapidOCR 兜底
- 百度、搜狗、360、必应多引擎反向图片搜索
- 地名逐级降级与离线车牌、区号、行政区查表
- photon、高德、百度地理编码降级链
- Esri 卫星图证据与视觉模型回验
- `report.json`、`evidence.txt` 完整证据链

### 安装

1. 下载并解压 `v1.0.zip`。
2. 进入 `GeoLocator` 文件夹。
3. 双击 `GeoLocator.exe`。
4. 在设置中配置 DeepSeek API Key，或通过 `DEEPSEEK_API_KEY` 环境变量提供。

### 重要限制

- 定位结果是概率性推断，不是实测或司法证据。
- AI、OCR、反向搜图和地理编码均可能错误。
- 联网定位会把照片或派生数据发送给配置的第三方服务。
- API Key 可能在本地配置中以明文保存，请自行保护。

### 隐私与伦理

只能处理你有权处理的照片。严禁用于跟踪、骚扰、人肉搜索、未经授权的监视或侵犯隐私。

完整声明：[DISCLAIMER.md](https://github.com/inkborne/photo-geolocator/blob/main/DISCLAIMER.md)

第三方许可：[THIRD_PARTY_NOTICES.md](https://github.com/inkborne/photo-geolocator/blob/main/THIRD_PARTY_NOTICES.md)

### SHA-256

`dcc16286efee7cfe55d21ddffc6d4cf2ed6cc1400eab8eb303c3cc53aebba8e7`
