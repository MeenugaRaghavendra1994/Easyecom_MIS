# Looker Studio dashboard: Malur Warehouse Performance

Looker Studio does not have an API to create or edit a report. So you must
connect the data and add the charts in Looker Studio by hand. This guide gives
every data source, formula and chart you need to rebuild the workbook
`Malur_Warehouse_Performance_Final_Snap.xlsx`.

## 1. Data sources

| Workbook sheet | Looker Studio data source |
| --- | --- |
| RAW | BigQuery table `easyecom-mis-54633.Easyecom_orders.easyecom_orders` |
| Working | BigQuery view `easyecom-mis-54633.Easyecom_orders.easyecom_orders_working` |
| Final Snapshot | Charts on page 1 of the report (below) |

The view `easyecom_orders_working` is created by
`bigquery/easyecom_working_view.sql`. It has one row per order and the same
columns and formulas as the Working sheet:

| Column | Formula |
| --- | --- |
| `order_id` | `Reference_Code` (one row per order) |
| `order_status`, `shipment_status`, `awb`, `courier_partner` | From the raw table |
| `order_date`, `order_time` | Date and time part of `Order Date` |
| `dispatch_date`, `manifest_time` | Date and time part of `Manifested At` |
| `order_to_manifest_hours` | Hours from Order Date to Manifested At. For pending orders: hours from Order Date to now |
| `tat_bucket` | <12 = `Below 12 Hours`, <24 = `12-24 Hours`, <36 = `25-36 Hours`, <48 = `37-48 Hours`, else `48+ Hours` |
| `tat` | `With in TAT` if hours < 24, else `Beyond TAT` |
| `dispatch_status` | `Dispatched` if Order Status = Shipped, else `Pending for Dispatch` |
| `ageing_days` | Days from Order Date to today (Asia/Kolkata) |
| `order_month` | Month only, full name (for example `October`) |
| `order_year` | Year only (for example `2026`) |
| `order_month_date` | First day of the month. Use it to sort the month chart |
| `data_updated_at` | Time of the last EasyEcom sync, in Indian time (from RAW `Updated_AT`). Type `TIMESTAMP`; the value is the Indian clock time, so Looker Studio shows Indian time |

The view reads the RAW table directly. When the daily sync replaces the RAW
table, the view shows the new data with no extra step.

To recreate the view in BigQuery, open BigQuery Studio and run the SQL in
`bigquery/easyecom_working_view.sql`.

## 2. Add the data source in Looker Studio

1. Open your report: https://datastudio.google.com/u/0/reporting/2e6ae90f-e162-4a60-9eb0-2e2a92cdee71/page/NKj4F/edit
2. Click **Add data** > **BigQuery** > **Custom query** (or **My projects**).
3. Project: `easyecom-mis-54633`.
4. Dataset: `Easyecom_orders`.
5. Table: `easyecom_orders_working`.
6. Click **Add** > **Add to report**.

## 3. Calculated fields (Working formulas)

In the data source, click **Add a field** for each formula below.
Use the exact field names `order_id`, `dispatch_status`, `tat`,
`order_date`, `order_month`, `order_year`, `ageing_days`.

| Field name | Formula | Type |
| --- | --- | --- |
| `Total Orders` | `COUNT_DISTINCT(order_id)` | Number |
| `Dispatched Within TAT` | `SUM(CASE WHEN dispatch_status = "Dispatched" AND tat = "With in TAT" THEN 1 ELSE 0 END)` | Number |
| `Dispatched Beyond TAT` | `SUM(CASE WHEN dispatch_status = "Dispatched" AND tat = "Beyond TAT" THEN 1 ELSE 0 END)` | Number |
| `Pending Orders` | `SUM(CASE WHEN dispatch_status = "Pending for Dispatch" THEN 1 ELSE 0 END)` | Number |
| `Overall SLA` | `SUM(CASE WHEN dispatch_status = "Dispatched" AND tat = "With in TAT" THEN 1 ELSE 0 END) / COUNT_DISTINCT(order_id)` | Percent |
| `SLA %` | `SUM(CASE WHEN dispatch_status = "Dispatched" AND tat = "With in TAT" THEN 1 ELSE 0 END) / COUNT_DISTINCT(order_id)` | Percent |
| `Data Updated At` | `MAX(data_updated_at)` | Date & time |

Overall SLA divides by all orders (dispatched + pending), same as the workbook.

## 4. Page 1: Final Snapshot

### Scorecards (row 1)

| Scorecard title | Metric |
| --- | --- |
| TOTAL ORDERS | `Total Orders` |
| DISPATCHED WITHIN TAT | `Dispatched Within TAT` |
| DISPATCHED BEYOND TAT | `Dispatched Beyond TAT` |
| OVERALL SLA | `Overall SLA` |
| PENDING ORDERS | `Pending Orders` |
| DATA UPDATED AT | `Data Updated At` (type: Date & time) |

### Month Wise SLA chart

- Chart type: **Bar chart** (or 3 scorecards with a date range filter).
- Dimension: `order_month` (month full name only).
- Add `order_year` as a filter or as a second dimension when the report has more than one year.
- Metric: `SLA %`.
- Sort by `order_month_date` ascending. Do not sort by `order_month`, because Looker Studio sorts month names by alphabet.
- This shows October, November, December values like the workbook.

### ORDERS DISPATCH SLA table (left table)

- Chart type: **Table**.
- Dimension: `order_date` (type Date).
- Metrics: `Total Orders`, `Dispatched Within TAT`, `Dispatched Beyond TAT`, `SLA %`.
- Sort: `order_date` ascending.
- In the chart **Style** tab, turn on **Show totals**.

### PENDING ORDERS AGEING table (right table)

- Chart type: **Table**.
- Filter: `Include` `dispatch_status` `Equal to` `Pending for Dispatch`.
- Dimension: `order_date`.
- Metrics: `Pending Orders`, `Ageing Days` (aggregation: **Average**, or **Max**).
- Optional: add `order_status` and `courier_partner` as extra dimensions.

## 5. Daily refresh

The GitHub workflow loads the RAW table at 09:00 AM, 01:00 PM and 05:00 PM IST.
Looker Studio reads the view live, so the report shows the new data on the
next refresh (Looker Studio refreshes BigQuery data every 15 minutes by
default; use **Refresh data** to update now).
