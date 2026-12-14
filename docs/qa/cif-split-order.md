# DATA-003 · CIF Hamburg split-order fixture

Use a fresh synthetic workspace and the same terms on both revisions. Quote 20,000 KGM in 800 bags of 25 kg each. Select USD, CIF Hamburg and separate fixed freight of USD 1,100 and insurance of USD 100 for the whole order. Leave the percentage insurance field empty. Use no discounts, fees, taxes, credits or other adjustments.

The price per kg covers merchandise only. Preserve revision 1 as a draft or superseded quote and accept revision 2 only. Apply the 30% advance once to the accepted CIF total. Set commission to 2% of the billed CIF amount for this scenario. If the selected agreement excludes charges, record that difference before testing and use a separate merchandise-only control.

| USD unless stated | Original quote | Accepted revision | Invoice A | Invoice B |
|---|---:|---:|---:|---:|
| Quantity in kg | 20,000 | 20,000 | 10,000 | 10,000 |
| Unit price | 1.45 | 1.43 | 1.43 | 1.43 |
| Merchandise | 29,000 | 28,600 | 14,300 | 14,300 |
| Freight | 1,100 | 1,100 | 550 | 550 |
| Insurance | 100 | 100 | 50 | 50 |
| CIF total | 30,200 | 29,800 | 14,900 | 14,900 |
| Advance applied | — | 8,940 | 4,470 | 4,470 |
| Balance to collect | — | 20,860 | 10,430 | 10,430 |
| Commission | — | 596 | 298 | 298 |

## Reconciliation

1. Link the buyer PO to revision 2. Confirm the proforma is USD 29,800 and the advance receipt is USD 8,940.
2. Ship 400 bags per shipment in separate months with distinct references. Allocate charges by quantity. Check that neither invoice repeats the full order charges.
3. Apply USD 4,470 of the advance and collect USD 10,430 on each invoice. Confirm two register entries, zero unshipped quantity and zero outstanding after the second payment.
4. Check the commission ledger separately. Commission is a seller expense and does not reduce the buyer's payment. A goods-only agreement would produce USD 572. Keep the independent USD 14,500 training example out of this run.

These are expected values for a synthetic test. Attach actual invoice, payment and register IDs to REL-003 after the staging run.
