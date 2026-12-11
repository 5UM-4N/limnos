-- A large model would set these (see "Partitioning and sort order" in the README); here they show it works.
{{ config(partitioned_by='year(ordered_at)', sorted_by='ordered_at') }}
select
    order_id,
    customer,
    cast(amount as decimal(10, 2)) as amount,
    cast(ordered_at as date) as ordered_at
from {{ ref('raw_orders') }}
