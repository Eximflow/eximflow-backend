# Lessons: money

- **Amounts respect the currency's minor units** (validate in the service, not just the schema). Why: JPY has 0 decimals and KWD 3; a 2-decimal assumption stores wrong amounts.
- **Reuse `app/schemas/money.py` (`Money`, `Notes`, `Reason`, `CurrencyCode`)**; never redefine them. Why: duplicated money types drifted on precision and validation.
- **`Decimal` NUMERIC(18,4) + `currency` char(3); never floats.** Why: hard rule 8; float rounding breaks reconciliation.
- **Tasks "for finance" are assigned by role/permission**, as existing timers do, not to `created_by`. Why: the creator may not be in finance or may leave.
- **Row locks on money rows use `populate_existing=True`** and are taken before mutating (flush before re-locking). Why: a stale identity-map object after the lock let a concurrent second decision act on old amounts/status (#1081).
