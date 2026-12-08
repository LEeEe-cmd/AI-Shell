import csv


def read_orders(path):
    with open(path, encoding='utf-8', newline='') as handle:
        return [
            (row['customer'], int(row['amount_cents']))
            for row in csv.DictReader(handle)
        ]
