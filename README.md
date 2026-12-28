# Radar Dashboard

极简零依赖的 Google Trends 热点词 + 竞品 Sitemap 新增内页聚合看板。纯 Python 标准库 + 单文件 HTML，同时支持 **本地读写模式** 与 **静态只读部署模式**。

在线预览：https://neoxue-ai.github.io/radar-dashboard/

## 特性

- **双模块独立页面**：左侧边栏切换 `Trends` 与 `Sitemap`，互不干扰。
- **Trends 每日存档**：按天切换历史榜单、筛选新发现/持续在榜、表头排序、点击词根快筛、一键复制关键词与跳转 `7d` / `90d` / Google 搜索；本地扫描时实时展示进度条与断点续跑。
- **Sitemap 增量监控**：按 `今日 / 7天 / 30天 / 全部` 与站点筛选新增内页，实时查看各站点健康状态。
- **双模式自适应**：
  - **本地模式**：通过 `server.py` 直连同级目录的 `trends-hotspot-radar` 与 `sitemap-monitor`，支持一键扫描、停止、断点续跑与在线编辑配置。
  - **静态部署模式**：部署到 GitHub Pages / Cloudflare Workers / 任意静态托管时自动降级为只读展示，直接读取仓库内的 [`data/snapshot.json`](./data/snapshot.json)（已公开样例与每日快照数据）。

## 本地使用

```bash
# 直接启动（独立克隆时会自动展示 data/snapshot.json 里的公开数据）
python3 server.py --open
```

macOS 也可直接双击 [`启动看板.command`](./启动看板.command) 一键打开。

如与本地采集脚本配合，目录结构保持平级即可（或通过 `TRENDS_DIR` / `SITEMAP_DIR` 环境变量指定）：

```text
工作流收纳/
├── radar-dashboard/
├── trends-hotspot-radar/
└── sitemap-monitor/
```

## 导出最新数据并更新线上站点

本地完成新一轮扫描后，导出静态快照并推送到 GitHub：

```bash
python3 server.py --export
git add data/snapshot.json
git commit -m "chore(data): update snapshot"
git push
```

## 静态部署

仓库根目录即为完整静态站点（`index.html` + `data/snapshot.json`），无需构建步骤：

- **GitHub Pages**：Repository Settings → Pages → Source 选择 `main` 分支 `/ (root)`，每次 `git push` 自动更新。
- **Cloudflare Workers / Pages**：直接将根目录作为静态资产发布即可。

## License

[MIT](./LICENSE)
