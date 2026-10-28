# 上游测试快照

本目录仅参与离线契约测试，不作为运行时模块安装到MP。

- `hddolby.py`、`mp-http.py`：来自 [jxxghp/MoviePilot](https://github.com/jxxghp/MoviePilot)，对应HDDolby Spider和HTTP工具，按该项目GPL-3.0许可保留。
- `qbittorrentapi-torrents.py`：来自 [rmartin16/qbittorrent-api](https://github.com/rmartin16/qbittorrent-api)，MIT许可见 `LICENSE-qbittorrent-api.txt`。
- 参考的MP SDK版本固定于本地开发快照，源码摘要由根目录 `source-manifest.json` 记录；不宣称与任意未来私有接口兼容。
- Vertex设计参考 [hmtdpetn/vertex-pt](https://github.com/hmtdpetn/vertex-pt) 家庭分支提交 `461dd02ba55be05027201573e35aaea0088ca89b`，MIT通知见仓库根目录。
