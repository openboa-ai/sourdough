# {Domain} data model

**Status** Draft · **Owner** {accountable role} · **Review** {pending or record}

**Basis** {state owner, authoritative types or schemas, migrations and consumer requirements}

## Identity and lineage

{Trace one value from its origin through validation and transformation to a reader. Diagram relationships among inputs, records and derived views where they exist. For a library, identify what belongs to the caller and how long returned values remain valid.}

| Entity | Identity and relationships | Authority | Integrity rule | Consumers |
|---|---|---|---|---|
| {value or record} | {key and cardinality} | {source and permitted writer} | {type or constraint symbol} | {readers and derived views} |

## Meaning and completeness

{Give units, precision, rounding, valid ranges and null semantics where applicable. Show how to distinguish an empty result from missing, inaccessible or incomplete data. How do readers and writers detect an invalid value?}

{For histories, distinguish event, receipt and observation times. Define revision order, source precedence, freshness limits and treatment of duplicates, gaps and late corrections.}

## Consistency and lifecycle

{State who may read, update and delete each fact. Which changes are atomic? If writers overlap, show a conflict, the losing writer’s result and the reconciliation rule.}

{For retained data, set retention and deletion rules. Identify what can be rebuilt, which evidence must survive and how to prevent a restore from reviving deleted records.}

## Evolution and recovery

| Change | Compatible readers and writers | Migration order | Recovery limit | Validation |
|---|---|---|---|---|
| {type or format revision} | {version interval} | {backfill, checkpoint and cutover if needed} | {last reversible step} | {compare identities and values} |

| Checkpoint | Authoritative revision, live identities and tombstones | Stop condition and safe next action |
|---|---|---|
| Cutover | {compare the new view with the writer} | {show a swapped identity with equal totals} |
| Restore | {replay through the required revision} | {check a stale replay or missing correction} |
| Rollback | {prove the old reader preserves the same corrections and deletions} | {if unverified, hold rollback and name a safe alternative} |
