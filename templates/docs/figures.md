# Visual specification templates

[Document catalog](README.md#catalog) · [Authoring standard](README.md)

Select the view that answers the reader’s question. The diagrams below use generic notation to demonstrate layout and direction. Replace the labels, relationships and descriptions together. None of the diagrams represents a deployed system.

Choose one view per unresolved question. A library may need only a sequence
or a table. An operator deciding on recovery needs a state transition or an
observed trace. Never infer deployment or authority from a logical drawing.
Use text alone when a diagram adds no distinction.

## Figure contract

Copy this block into the owning document. Keep the editable source with the document. Use Mermaid for maintainable diagrams, SVG for custom vector graphics and a lossless raster for captured pixels.

```markdown
{Sentence introducing the question and scope.}

![{Short description of the relevant relationship or finding}]({relative-path})

**Figure {ID}. {Descriptive title}.** {Interpretation, scope and exclusions.}

{Text equivalent or link to the backing table. Define line styles, symbols and units.}
Source — {editable source or query, revision, observation window and owner, reproduction command}
```

For inline Mermaid replace the image line with a fenced diagram. Supply an accessible title and description. Use a stable figure reference within the document.

- Use a single abstraction level per view. Keep names identical across prose, diagrams, schema symbols and test traces.
- Assign one meaning to an arrow in each diagram. Label its direction and payload, operation or dependency. Draw separate arrows for distinct reverse flows.
- Label boundaries explicitly. Nesting means containment only in the view specified by its caption. Draw a store separately from the component that owns it.
- Use words, symbols and line patterns in addition to color. Avoid opaque abbreviations, clipped labels, overlapping edges and unexplained icons.
- Review at the destination width and in light and dark themes. Split dense views into smaller scopes. Provide a text equivalent and a full-size view when required.

## 1. System context

**Question** Who interacts with the system and where does responsibility end? Use named actors and external systems. Omit runtime placement.

```mermaid
flowchart TB
    accTitle: System context
    accDescr: An actor requests a capability from the system in scope. The system invokes an external dependency.
    U["Actor or role"] -->|Requests capability| S["System in scope"]
    S -->|Invokes operation| X["External system"]
```

**Caption fields** System boundary, external actors, relationship direction and excluded responsibilities.

## 2. Applications and data stores

**Question** Which applications exchange data, and where is it stored? Use a single system boundary. Show the purpose and protocol of each connection. Reserve machine placement and replica counts for the deployment view.

```mermaid
flowchart TB
    accTitle: Applications and data stores
    accDescr: A client submits a request to an application over HTTPS. The application persists a record in a database and publishes a file to object storage.
    subgraph S["System boundary"]
        C["Client application"] -->|Submits request over HTTPS| A["Server application"]
        A -->|Writes record via database protocol| D[("Database")]
        A -->|Publishes file over HTTPS| F[("Object storage")]
    end
```

**Caption fields** Application responsibilities, store ownership, protocol, payload and unresolved dependencies.

## 3. Logical components

**Question** Which component owns each decision and state transition? Show the internal responsibilities of one application. Reference interface names.

```mermaid
flowchart TB
    accTitle: Component responsibilities
    accDescr: An interface forwards a command to a state owner. The owner requests validation and forwards a committed event to a projection component.
    subgraph S["Server application"]
        A["Request handler"] -->|Submits command| B["State owner"]
        B -->|Requests validation| C["Constraint checker"]
        B -->|Forwards committed event| D["Projection builder"]
    end
```

**Caption fields** Scope, interface identifiers, authoritative writer, synchronous and asynchronous semantics.

## 4. Deployment topology

**Question** Which runtime resources share a failure domain? Use one environment per view. Label traffic by transport and direction.

```mermaid
flowchart LR
    accTitle: Runtime placement
    accDescr: A client sends an HTTPS request to a process in one failure domain. The process writes through a separate storage endpoint.
    U["Client process"] -->|HTTPS request| P
    subgraph A["Failure domain A"]
        P["Application process"]
    end
    subgraph B["Failure domain B"]
        D[("Storage endpoint")]
    end
    P -->|Database protocol| D
```

**Caption fields** Environment, deployment units, route, external dependency, resource ownership and shared failure conditions. Cite observed placement separately.

## 5. Interaction sequence

**Question** In what order can effects occur? Use participants that can act independently. Mark request identity, authoritative commit, timeout and recovery observation.

```mermaid
sequenceDiagram
    accTitle: Request and uncertain response
    accDescr: The owner commits once. The caller receives a receipt or queries status for the same request after a timeout.
    participant C as Caller
    participant O as State owner
    C->>O: Request with operation ID
    O->>O: Commit effect and receipt
    alt Receipt delivered
        O-->>C: Confirmed result
    else Response lost
        C->>O: Query by operation ID
        O-->>C: Observed status
    end
```

**Caption fields** Preconditions, meaning of solid requests and dashed responses, irreversible effect, outstanding uncertainty and related cases.

## 6. State machine

**Question** Which transitions are valid for one entity? Label each transition with an event and guard where relevant. Show terminal states and interruption explicitly.

```mermaid
stateDiagram-v2
    accTitle: Operation lifecycle
    accDescr: Submission enters pending. Evidence confirms completion directly or after reconciliation. A timeout alone leaves the outcome unknown.
    [*] --> Pending : Submit
    Pending --> Confirmed : Receipt verified
    Pending --> Unknown : Deadline elapsed
    Unknown --> Confirmed : Effect verified
    Unknown --> Rejected : Nonexecution verified
    Confirmed --> [*]
    Rejected --> [*]
```

**Caption fields** Entity identity, initial and terminal states, guard definitions, prohibited transitions and corresponding formal actions.

## 7. Entity relationships

**Question** Which identifiers and constraints connect the records? Use the owning schema’s names and cardinality. State whether a relationship is logical or enforced.

```mermaid
erDiagram
    accTitle: Entity and revision identity
    accDescr: An entity has zero or more revisions. Each revision belongs to exactly one entity.
    ENTITY ||--o{ REVISION : has
    ENTITY {
        string entity_id PK
    }
    REVISION {
        string revision_id PK
        string entity_id FK
    }
```

**Caption fields** Key notation, optionality, cardinality, ownership and migration reference. PK denotes a primary key and FK a foreign key.

## 8. Data flow and trust boundaries

**Question** Which data crosses a trust boundary and where is the policy enforced? Arrows denote data movement, independent of the network initiator.

```mermaid
flowchart LR
    accTitle: Data flow across a trust boundary
    accDescr: An external producer submits untrusted input. A validation boundary releases only authorized fields to the consumer.
    P["External producer"] -->|Untrusted input| G
    subgraph T["Controlled trust domain"]
        G["Policy enforcement"] -->|Authorized fields| C["Consumer"]
        G -->|Decision record| L[("Audit store")]
    end
```

**Caption fields** Data classification, source, destination, enforcement point, rejected-input handling and retention policy.

## 9. Quantitative chart

**Question** Which comparison changes a decision? Use a line for an ordered time series, bars for categories, a distribution for variability and a scatter plot for association. Use a table when exact values determine the decision.

| Chart element | Required specification |
|---|---|
| Title and population | {claim, population, selection criteria, environment and observation interval} |
| Horizontal axis | {variable, unit, interval, time zone, order and scale} |
| Vertical axis | {metric link, unit, denominator, scale and baseline} |
| Series and encoding | {comparator, grouping, direct labels and redundant line or marker styles} |
| Uncertainty | {sample size, independent unit, interval method and omitted observations} |
| Interpretation | {decision boundary, important exception and unsupported inference} |
| Reproduction | {query, dataset revision, transformation and exact data table} |

Use zero-based bars. Disclose truncated or logarithmic scales. Preserve gaps in missing time series. Show observed, estimated and simulated values separately. A chart requires actual data and a reproducible source.

## 10. Evidence table

**Question** Can a reviewer reconstruct the comparison? Align numeric columns, name units in headers and state the aggregation rule.

| Subject and revision | Window | Numerator | Denominator | Result and unit | Status | Source |
|---|---|---:|---:|---:|---|---|
| {identifier} | {interval} | {value} | {base} | {value} | {coverage} | {record} |

{Define rounding, null values, exceptions and totals. Link the source rows for any aggregate.}

## 11. Interface capture

**Question** What can an authorized user observe or do in this state?

| Capture field | Value |
|---|---|
| Surface and task | {screen, role, action and acceptance case} |
| Provenance | {wireframe, fixture or running build, revision, target, date} |
| Presentation | {viewport, scale, theme, locale and input mode} |
| Evidence | {redacted capture, alt text, focus order and expected visible state} |
| Comparison | {paired state, equal viewport and change under review} |

Place callouts outside the content they explain. Keep instructions and labels available as text. Remove sensitive details before distribution.
