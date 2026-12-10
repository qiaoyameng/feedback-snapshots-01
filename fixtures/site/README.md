# 合作站库存目录夹具站点

这是题目场景的可直接打开、可逐页查实的静态站点，也是 `inventory.py` 的默认演示数据源。

## 页面与事实

| 文件 | 角色 | 关键事实 |
| --- | --- | --- |
| `index.html` | 首页（生产入口接收的库存目录 HTML） | 常规主体「当前库存」报 **7** 件，链接 `/B.html`；`<noscript>` 备用主体同名栏目报 **9** 件，链接 `/C.html` |
| `B.html` | 脚本模式对应的详情分册 | 商品 `s1` 的发布版本为 **1**（`data-version="1"`）；其 `<noscript>` 备用内容含一条回到 `/index.html` 的边 |
| `C.html` | noscript 模式对应的详情分册 | 商品 `s1` 的发布版本为 **2**（`data-version="2"`）；表格内的尾页提示 `p.tail-hint`（含指向 `/D.html` 的边）经 html5lib 构树后被 foster 到 `table` 之外 |
| `D.html` | 同站登记的「另一页面」 | 常规树内边指向 `/index.html`；`<noscript>` 备用边指向另一个分册 `/E.html` |
| `E.html` | 另一个分册 | 仅在 noscript 模式下由 D 的备用边可达，不覆盖首页两个栏目本身 |
| `style.css` | 直接浏览器打开时的样式 | 无逻辑作用 |

## 两种解析模式

- 允许脚本的作业：`inventory.normalize_mode("script")` → `html5lib` 的 `scripting=True`，
  `<noscript>` 内容按 RAWTEXT 处理，树中只选常规栏目 → 7 件、`s1` 版本 1，请求仅 `index.html` + `B.html`。
- 禁用脚本的作业：模式 `noscript` → `scripting=False`，`<noscript>` 内容被构造成子树，
  选备用栏目 → 9 件、`s1` 版本 2，请求仅 `index.html` + `C.html`。

## 复现核查

```sh
# 零依赖断言（使用仓库 .venv 或任意装有 html5lib 依赖的 Python 3.8+）
.venv/bin/python inventory.py check

# 跑完整双模式流程并生成回执与可打开报告
.venv/bin/python inventory.py demo
open inventory_output/inventory_report.html
```

也可以直接用浏览器打开 `index.html` 观察：脚本启用时只看到常规的 7 件栏目。
