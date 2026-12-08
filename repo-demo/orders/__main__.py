import argparse

from .main import build_summary


def main():
    parser = argparse.ArgumentParser(description='按客户汇总订单金额')
    parser.add_argument('input_csv', help='输入订单表')
    parser.add_argument('output_csv', help='新建的汇总表')
    args = parser.parse_args()
    customers = build_summary(args.input_csv, args.output_csv)
    print(f'已汇总 {customers} 位客户')


if __name__ == '__main__':
    main()
