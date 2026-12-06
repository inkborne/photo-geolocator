# Third-party notices

GeoLocator is MIT licensed. Third-party components, data sources, and services
retain their own licenses and terms.

## Methodology and lookup data

- Project: Oldcircle/geo-sleuth
- Source: https://github.com/Oldcircle/geo-sleuth
- License: MIT
- License text: `THIRD_PARTY_LICENSES/geo-sleuth-MIT.txt`

The geolocation methodology and portions of the lookup-data design are informed
by geo-sleuth. The upstream MIT notice is preserved.

## Python dependencies

- Pillow and pillow-heif
- NumPy
- requests
- RapidOCR ONNX Runtime
- Playwright
- PyInstaller for release builds

Refer to each package's distribution metadata for its complete license and
notice text. Build and runtime dependencies are declared in
`requirements.txt` and `requirements-dev.txt`.

## Maps, imagery and geocoding

- Satellite imagery: Esri / Maxar and their data providers
- Geocoding and map data: photon, OpenStreetMap contributors, AMap, Baidu Maps
- Reverse-image search: Baidu, Sogou, 360, Bing and their content providers

These services may impose attribution, usage, rate, copyright, privacy, or
commercial-use requirements. Users are responsible for complying with them.
GeoLocator does not grant rights to third-party imagery, map data, search
results, trademarks, or model outputs.
