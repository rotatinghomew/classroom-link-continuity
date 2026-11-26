# 随书链接停用与课堂资源替换

本项目资料用于跨单位交接演练。记录和名称均为合成，时间、角色与对象编号在同一份资料内保持原始对应。

## 资料格式

`data/` 按来源分存 UTF-8 JSON 对象数组，`data/format.json` 描述各来源字段、引用和单号作用域。对象中的空值表示材料未提供相应事实，具体含义见后文。

books 的 code 标识印刷批次的实际页内位置。相同 ISBN、页码和版本可以对应不同印次。citations 是申请送审的用途记录，school 为 * 时申请覆盖全部校点。resources 的 locator 为合成地址，digest 是包方提供的内容标识，替换后可维持同一 locator。lessons 和 schools 给出网关模式、实际课时及最长离线许可分钟数。演练交换由网关外部受理，包应可按学校、用途和资源版次关联。

## 合作方接口
启动本地伙伴服务
```bash
python3 partner/server.py --port 8087
```
受理使用 `POST /packages`，查询使用 `GET /packages/{operation_id}`。输入 UTF-8 JSON，`operation_id` 是调用方提供的操作号，`action` 及其必填字段见 `partner/exchange.json`。字段空间只供本地演练，不对应任何线上账户。
首次受理回 202，回执可先显示 `accepted`，演练伙伴在后续查询返回 `completed`、`receipt_id` 及原受理单。相同操作号和相同输入可再次受理，内容不符回 409。查询未知操作号回 404。用 `--disconnect-after-accept` 可模拟合作方收到新单后连接中断。伙伴进程重启会清空演练回执。

## 本地使用

使用 Python 3.11.2 标准库。检查样例数据及随附的本地接口契约时，在本项目根目录运行：

```bash
python3 -m unittest discover -s tests -v
```

## 资源服务

本仓库还提供一个教材配套资源后端：编辑提交书版/印刷码、资源版本、校点、课时与
送审用途，审核员对具体用途发布或停用，服务据此维护在线入口与教室网关的交付/
撤回，并允许按印刷码查询当前公开结果、审核与依据、各校点交付进展。

```bash
python3 partner/server.py --port 8087                                  # 演练伙伴
python3 -m app.seed --db var/demo.sqlite3                              # 装载 data/
python3 -m app.http --port 8080 --db var/demo.sqlite3 \
    --partner http://127.0.0.1:8087/packages                           # 资源服务
```

接口、状态语义与取舍见 [docs/service.md](docs/service.md)。
