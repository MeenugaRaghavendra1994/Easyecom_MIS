-- "Working" sheet of the dashboard as a BigQuery view.
-- Source: RAW table = easyecom-mis-54633.Easyecom_orders.easyecom_orders
-- Output: one row per order (Reference_Code) with the same columns and
-- formulas as the "Working" sheet in Malur_Warehouse_Performance_Final_Snap.xlsx.
--
-- Rules (checked against the workbook):
--   * Order to Manifest = hours from Order Date to Manifested At.
--     For pending orders (Order Status is not Shipped) = hours from Order Date to now.
--   * TAT Bucket: <12 = Below 12 Hours, <24 = 12-24 Hours,
--                 <36 = 25-36 Hours, <48 = 37-48 Hours, else 48+ Hours.
--   * TAT: With in TAT if Order to Manifest < 24 hours, else Beyond TAT.
--   * Dispatch Status: Dispatched if Order Status = Shipped,
--                      else Pending for Dispatch.
--   * Ageing = days from Order Date to today (Asia/Kolkata).

CREATE OR REPLACE VIEW `easyecom-mis-54633.Easyecom_orders.easyecom_orders_working` AS
WITH raw AS (
  SELECT
    Reference_Code,
    Order_Status,
    Shipping_Status,
    AWB_No,
    SAFE_CAST(Order_Date AS DATETIME) AS order_dt,
    SAFE_CAST(Manifested_At AS DATETIME) AS manifest_dt,
    SAFE_CAST(Updated_AT AS DATETIME) AS updated_at,
    Courier
  FROM `easyecom-mis-54633.Easyecom_orders.easyecom_orders`
),
per_order AS (
  SELECT
    Reference_Code AS order_id,
    ANY_VALUE(Order_Status) AS order_status,
    ANY_VALUE(Shipping_Status) AS shipment_status,
    ANY_VALUE(AWB_No) AS awb,
    MIN(order_dt) AS order_dt,
    MAX(manifest_dt) AS manifest_dt,
    ANY_VALUE(Courier) AS courier_partner
  FROM raw
  GROUP BY Reference_Code
),
calc AS (
  SELECT
    *,
    DATE(order_dt) AS order_date,
    TIME(order_dt) AS order_time,
    DATE(manifest_dt) AS dispatch_date,
    TIME(manifest_dt) AS manifest_time,
    CASE
      WHEN order_status = 'Shipped'
        THEN DATETIME_DIFF(manifest_dt, order_dt, SECOND) / 3600.0
      ELSE DATETIME_DIFF(CURRENT_DATETIME('Asia/Kolkata'), order_dt, SECOND) / 3600.0
    END AS order_to_manifest_hours
  FROM per_order
),
bucketed AS (
  SELECT
    *,
    CASE
      WHEN order_to_manifest_hours < 12 THEN 'Below 12 Hours'
      WHEN order_to_manifest_hours < 24 THEN '12-24 Hours'
      WHEN order_to_manifest_hours < 36 THEN '25-36 Hours'
      WHEN order_to_manifest_hours < 48 THEN '37-48 Hours'
      ELSE '48+ Hours'
    END AS tat_bucket
  FROM calc
)
SELECT
  order_id,
  order_status,
  shipment_status,
  awb,
  order_date,
  dispatch_date AS manifest_date,
  order_date AS order_date_check,
  order_time,
  dispatch_date,
  manifest_time,
  ROUND(order_to_manifest_hours, 2) AS order_to_manifest_hours,
  tat_bucket,
  IF(order_to_manifest_hours < 24, 'With in TAT', 'Beyond TAT') AS tat,
  IF(order_status = 'Shipped', 'Dispatched', 'Pending for Dispatch') AS dispatch_status,
  DATE_DIFF(CURRENT_DATE('Asia/Kolkata'), order_date, DAY) AS ageing_days,
  courier_partner,
  CAST(NULL AS STRING) AS quantity,
  -- Helpers for Looker Studio filters and charts.
  -- order_month = month only (full name, like the workbook).
  -- order_year = year, in its own column.
  FORMAT_DATE('%B', order_date) AS order_month,
  FORMAT_DATE('%Y', order_date) AS order_year,
  DATETIME_TRUNC(order_dt, MONTH) AS order_month_date,
  -- Time of the last EasyEcom sync (from the RAW table Updated_AT column).
  -- RAW Updated_AT is already Indian time (Asia/Kolkata). It is stored here as
  -- TIMESTAMP without conversion, so Looker Studio shows the Indian time.
  -- (Looker Studio shows every TIMESTAMP in UTC.)
  TIMESTAMP((SELECT MAX(updated_at) FROM raw)) AS data_updated_at
FROM bucketed
