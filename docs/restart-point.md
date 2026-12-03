# From which height restart the indexer?

## Context
The process A indexed from genesis block up to height N, with the failures saved in the dead-letter-queue (`dlq`) table.

When restarting the indexer, at start the process B will have to:
1. Get the DLQ height from DB and process them
2. Compute which block height it should start from indexing again

(1) pattern is quite natural: get the list of DLQ block heights, index them, and depending of the success or not of the ingestion: remove from DLQ DB or increase the `attempts` column.

(2) is more tricky and need clear design choice, as we want to take into consideration a potential discontinuisity and some blocks missing in the DB (neither in `blocks` or `dlq` table). This could happen because of abrupt stop of coroutines, especially knowing that they aren't processing the blocks in a sequential manner.

## The problem to solve
Let's declare:

- `N`: the highest block height in the DB (`blocks` and `dlq`)
- `N+1`: the height we want our indexer to start from (after DLQ processing)
- `P = N*(N+1)/2`

We know that mathematically: 
```
sum(from=0, to=n) = n*(n+1)/2
```

We want to start by computing the sum `S` of all our height stored in DB:
```
S = {sum(height) for height in `blocks`} + {sum(height} for height in `dlq`}
```

This can be done efficiently with these SQL queries:
```sql
# update the table visibility map 
VACUUM blocks, dlq;

# create indexes
CREATE INDEX idx_blocks_height ON blocks(height);
CREATE INDEX idx_dlq_height ON dlq(height);

# compute S
SELECT
    COALESCE((SELECT SUM(height) FROM blocks), 0)
  + COALESCE((SELECT SUM(height) FROM dlq), 0) AS total_sum;

# compute N
SELECT GREATEST(
    COALESCE((SELECT MAX(height) FROM blocks), 0),
    COALESCE((SELECT MAX(height) FROM dlq),    0)
) AS max_height;
```

## Cases
Depending of the results, different cases appear.

### 1. `S == P`
In this case, there is a continuosity between all our blocks. Naturally, after processing the DLQ blocks, we can proceed from the block `N+1`.


### 2. a. `S < P`
In this case, it means: some block heights in `[0,N]` has been left behind and can't be find either in the `dlq` or `blocks` tables. 

The missed blocks could be fined using this query:
```sql
WITH gaps AS (
    SELECT generate_series(height + 1, next_height - 1) AS h
    FROM (
        SELECT height, LEAD(height) OVER (ORDER BY height) AS next_height
        FROM blocks
    ) t
    WHERE next_height - height > 1
)
SELECT h FROM gaps
WHERE NOT EXISTS (SELECT 1 FROM dlq WHERE dlq.height = gaps.h);
```

### 2. b. `S > P`

This case is mathematically impossible. 
Let's prove it simply by calling `Sum{gaps}` the sum of block heights that are missing in the DB.

Then we have:
```
    P = N*(N+1)/2 = Sum{dlq} + Sum{blocks} + Sum{gaps} 

<=> P = S + Sum{gaps}

 => P >= S      as Sum{gaps} >= 0 (sum of non-negative integers)
```
