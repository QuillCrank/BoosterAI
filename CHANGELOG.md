# Changelog

## 0.2.203

### Fixed

- Keep stdout under caller control when Review Delivery runs through embedded runpy. Standalone CLI output is unchanged.

### Release artifact

- Release ZIP: `booster-ai-0.2.203.zip`
- ZIP SHA-256: `f8d07cb11a055d0f2549a7198a63bf03197249a97c7b83e9563b0738a998089c`
- Runtime manifest SHA-256: `06045a93a36b6efe44239a8e69d92cefcf25973ed31d784f0ba97247ce7e4269`
- Runtime source commit: `fd17e2f0118d3e267f6be263bc162c44c1c00f2c`

## 0.2.202

### Fixed

- Preserve LF in the plugin attributes and Dispatcher Windows launcher when Git checks out a Marketplace with CRLF enabled.

### Release artifact

- Release ZIP: `booster-ai-0.2.202.zip`
- ZIP SHA-256: `5409db089eb8dc34e34ea57658935001987d6ac77ecd42229c2e5c6f8fa87dc7`
- Runtime manifest SHA-256: `a8900cd4318437c9612d0b3a751c9aa87e8432a7931a9841855a8d60196fe489`
- Runtime source commit: `ff88976828969b7c6e5b170d24097972ee60dde2`

## 0.2.201

### Changed

- Respect thematic separators and preserve task line numbers with CR or mixed line endings in Records Preview.
- Accept pre-1970 file modification times in Windows runner receipt verification.
- Use the five-hour quota window when the weekly window has yet to start.

- Include Windows runner evidence guidance in the Harness policy fingerprint so changes invalidate previously verified evidence.

### Release artifact

- Planned release ZIP: `booster-ai-0.2.201.zip`
- ZIP SHA-256: `519191490dc093b763f2ab047ffc1efb3ea78224c68b81c049cb9f131737d66c`
- Runtime manifest SHA-256: `b3955056595b15d6ee315c1bdc9cdf4c85cfa2bdabb464588d77d86af48ddfd3`
- Runtime source commit: `80ae7402aa82ff15aa28df4cc293ce4c4a6d3c67`
