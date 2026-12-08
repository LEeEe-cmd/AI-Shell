# 订单汇总示例

这个项目读取一份订单 CSV，按客户累加金额，再生成客户汇总表。金额用整数分表示。

## 运行

在本目录执行以下命令。需要 Python 3.9 或更新版本，使用标准库。

    python3 -m orders example-orders.csv summary.csv

输入表有 customer 和 amount_cents 两列，输出表有 customer 和 total_cents 两列。程序会创建新的输出文件。

## 目录

- orders/ 包含命令行入口、订单读取、金额汇总和 CSV 导出。
- tests/ 包含按客户汇总的单元测试。
- example-orders.csv 提供演示用的数据。

## 测试

    python3 -m unittest discover -s tests -v
