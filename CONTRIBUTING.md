# 参与贡献

感谢关注 FrameMark。本项目为本地离线桌面工具，遵循「最小必要」原则，欢迎针对缺陷与核心体验的精简 PR。

## 开发环境

```bash
python -m pip install -r requirements.lock.txt
python run.py
```

## 提交前检查

```bash
python -m unittest discover -s tests -p 'test_*.py'
node --check src/web/app.js
```

两项检查与 GitHub Actions CI 一致，均为通过后方可合并。

## 提交约定

- 一个 PR 解决一个问题，避免夹带 `data/`、`output/`、`models/`、打包产物等二进制文件。
- 涉及帧号、时间码或导出格式的改动，请补充对应单元测试。
- 本项目以 GPLv3 授权；提交即视为同意以 GPLv3 分发您的贡献。
