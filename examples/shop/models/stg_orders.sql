select
    order_id,
    customer,
    cast(amount as decimal(10, 2)) as amount,
    cast(ordered_at as date) as ordered_at
from {{ ref('raw_orders') }}
