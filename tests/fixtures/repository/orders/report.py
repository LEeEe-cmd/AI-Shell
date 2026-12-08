import csv


def write_summary(path, totals):
    with open(path, 'x', encoding='utf-8', newline='') as handle:
        output = csv.writer(handle)
        output.writerow(('customer', 'total_cents'))
        output.writerows(sorted(totals.items()))
