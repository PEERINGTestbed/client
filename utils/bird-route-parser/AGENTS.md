# bird-route-parser: agent instructions

`parse.py` converts the text output of BIRD 2's `birdc` (`show route all` or
`show protocols all`) into JSON Lines (JSONL), with one JSON object per route or
per BGP session.

## Calling the tool

```sh
./parse.py --in FILE --out FILE (--route | --protocols)
```

| Flag | Meaning |
|---|---|
| `--in FILE` | Required. BIRD text output. Use `-` for stdin. A name ending in `.gz` is decompressed. |
| `--out FILE` | Required. JSONL output. Use `-` for stdout. A name ending in `.gz` is gzip-compressed. |
| `--route` | Parse `show route ... all` output. |
| `--protocols` | Parse `show protocols all` output. |

You must pass exactly one of `--route` or `--protocols`. The `--bird1` flag no
longer exists, although `../dump-peer-routes.sh` still passes it.

The tool needs only the Python 3 standard library. Run it from this directory, or
call it by path: it imports the `parsers` package from the directory that holds
the script.

Examples:

```sh
echo "show route table rtup all" | birdc -r -s /path/to/bird.ctl > routes.txt
# Strip the birdc banner and table header first (see "Input requirements").
./parse.py --in routes.txt --out routes.jsonl.gz --route

birdc -r -s /path/to/bird.ctl show protocols all | ./parse.py --in - --out - --protocols
```

### Logging, exit status and failures

- Logging runs at the most verbose level and writes many DEBUG lines to
  **stderr**. Redirect stderr (`2>/dev/null` or `2>parse.log`) so it does not mix
  with the data.
- On success, the exit status is 0.
- When the parser meets a line it cannot handle, it raises an `AssertionError`
  that quotes the line (for example, `Could not parse SUMMARY_RE on line: [...]`)
  and exits with status 1. **The output file is left partially written**, so
  check the exit status before using it.
- A route attribute that the tool cannot parse is skipped with a WARNING on
  stderr and is left out of that route's `attributes`.

## Input requirements

### `--route`

The input must contain only route entries from `show route ... all`. Remove
everything else first, including the `BIRD x.y.z ready.` banner, the
`Table master4:` header and blank lines. `../dump-peer-routes.sh` removes them
with `sed` and `tail -n +4`. Each route entry has these lines:

```
184.164.240.0/24     unicast [up_2_65002 20:07:01.123] * (100) [AS65002i]
	via 10.100.0.122 on eth1
	Type: BGP univ
	BGP.origin: IGP
	BGP.as_path: 65002 47065
	BGP.local_pref: 100
```

- `rtype` must be `unicast` or `unreachable`. A `unicast` route must be followed
  by exactly one `via <addr> on <iface>` line. Other route types, multipath next
  hops and `dev`-only next hops cause a failure.
- The timestamp in brackets must be one token. BIRD's default `timeformat`
  prints one token: the time (`20:07:01.123`) for entries under 20 hours old,
  and the date (`2025-11-26`) for older ones. If BIRD is configured to print the
  date and time together (for example, `timeformat route iso long`), parsing
  fails.
- Alternate routes for the same prefix are supported. BIRD prints them with a
  blank network column, and the parser gives them the `net` of the route above.

### `--protocols`

- The `BIRD x.y.z ready.` banner may appear as the first line.
- The next line must be the header, `Name Proto Table State Since Info` (matched
  without regard to case).
- Only protocols of type `BGP` are written to the output. All other protocols are
  skipped.
- A protocol's indented detail block ends at the first blank line.

## Output format

The output is JSONL in UTF-8, with one JSON object per line. The key order in
each object is not guaranteed.

### `--route`: one object per route

```json
{"net": "184.164.240.0/24", "rtype": "unicast", "proto": "up_2_65002",
 "since": "20:07:01.123", "from": "from 10.0.0.1", "primary": "*",
 "info": "(100) [AS65002i]", "via": "10.100.0.122", "iface": "eth1",
 "attributes": {"Type": "BGP univ", "BGP.origin": "IGP",
                "BGP.as_path": [65002, 47065], "BGP.next_hop": "10.100.0.122",
                "BGP.med": 10, "BGP.local_pref": 100,
                "BGP.community": "(47065,1) (65002,2)",
                "BGP.large_community": "(47065, 100, 3356)"}}
```

(The example is wrapped here for readability. In the file, each object is on one
line.)

| Key | Type | Present | Notes |
|---|---|---|---|
| `net` | string | always | Prefix, such as `184.164.240.0/24` or `2804:269c::/32`. Alternate routes repeat the prefix of the route above them. |
| `rtype` | string | always | `unicast` or `unreachable`. |
| `proto` | string | always | Name of the BIRD protocol that holds the route (for a BGP route, the session it was learned from). |
| `since` | string | always | Timestamp exactly as BIRD printed it, such as `20:07:01` or `2025-09-04`. The format depends on BIRD's `timeformat` and the route's age. |
| `from` | string | only if printed | Includes the literal prefix, such as `"from 169.254.169.254"`. |
| `primary` | string | only if printed | `"*"` for the best route, `"!"` for a sync error. |
| `info` | string | always | The rest of the summary line, such as `"(100/?) [AS3356i]"`. It is not parsed further. |
| `via` | string | `unicast` only | Next-hop address. |
| `iface` | string | `unicast` only | Outgoing interface. |
| `attributes` | object | always | One key for each `Name: value` detail line. The names are exactly as BIRD prints them. |

Rules for values in `attributes`:

- `BGP.as_path` is a **list of integers**. If the path contains an AS set
  (`{...}`) or a dotted ASN, the value is `null`. If the path is empty, the key is
  missing.
- `BGP.med` and `BGP.local_pref` are **integers**.
- Every other attribute is a **string**, with whitespace trimmed and no further
  parsing. For example, communities stay as `"(a,b) (c,d)"`, large communities
  stay as `"(a, b, c)"`, and flag attributes such as `BGP.atomic_aggr` have the
  value `""`.
- Optional attributes are missing when BIRD did not print them. Use
  `.get()`-style access.

### `--protocols`: one object per BGP protocol

```json
{"name": "up_2_65002", "proto": "BGP", "table": "---", "state": "up",
 "since": "2025-11-26", "info": "Established",
 "details": {"BGP state": {"BGP state": "Established",
                           "Neighbor address": "10.100.0.122",
                           "Neighbor AS": 65002, "Hold timer": "200.5/240"},
             "Channel ipv4": {"State": "UP", "Table": "master4",
                              "Preference": 100, "Input filter": "ACCEPT",
                              "Routes": "5 imported, 0 exported, 5 preferred"}}}
```

- The top-level keys `name`, `proto`, `table`, `state`, `since` and `info` are
  the columns of the summary line, as strings with whitespace trimmed. `since` is
  the first token after `state`. Everything after it goes into `info`, including
  any extra spacing, such as `"Active        Socket: Connection refused"`.
- `details` is a tree built from the indentation of the lines below the summary
  line:
  - A `Key: value` line becomes `"Key": value`. The value is an int if the whole
    value is an integer. Otherwise it is a string. For example, `"Routes"` stays
    a string.
  - A line without a colon becomes `"Line text": null`, unless more-indented
    lines follow it. In that case its value is an object holding those lines
    (for example, `"Channel ipv4"`).
  - If a `Key: value` line has more-indented lines below it, the value becomes an
    object holding those lines, and the original value is kept inside it under
    the same key. In the example, `details["BGP state"]["BGP state"]` is
    `"Established"`.
  - A protocol with no detail lines has `"details": {}`.

## Code layout

- `parse.py` contains the command-line interface, `show_route()` and
  `show_protocols()`. Both take `(inputfd, outfd)` and write JSONL directly. They
  return nothing.
- `parsers/route.py` holds the route regular expressions (`SUMMARY_RE`,
  `VIA_RE`) and `DETAILS_PARSERS`, which assigns the int and int-list parsers to
  attributes. To give another attribute a type, add it to that table.
- `parsers/protocols.py` holds the protocol header and summary regular
  expressions and `SUPPORTED = {"BGP"}`.
- `parsers/util.py` holds the line parsers shared by both modes and
  `parse_by_indentation()`, which builds the protocol `details` tree.
- `unittests.py` is **out of date**. It targets the BIRD 1 format and an older
  function signature, and all of its tests currently fail. Do not use it to
  check changes. Instead, run `parse.py` on a sample input and inspect the JSONL.
