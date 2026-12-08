def sum_by_customer(orders):
    totals = {}
    for customer, cents in orders:
        totals[customer] = totals.get(customer, 0) + cents
    return totals
