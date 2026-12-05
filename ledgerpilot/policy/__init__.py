"""В LP-01 разрешены только перечисленные операции чтения."""

YOOKASSA_READS = frozenset({
    "get_payment", "get_payments", "get_invoice", "get_refund", "get_refunds", "get_receipts",
})


def require_yookassa_read(tool: str) -> None:
    if tool not in YOOKASSA_READS:
        raise PermissionError("Операция вне списка разрешённых методов чтения")
