# Verify the synthetic payroll websites

These tests prove website behavior using real Chromium and independent backend
records. They do not run the client generator or prove generated-client behavior.
Each scenario gets a fresh local HTTPS website and disposable credentials. REST
and GraphQL run independently. No external payroll account is contacted.

## Public fixture contract

`docker/payroll_site.py` exports `PayrollSite(root, protocol="rest" | "graphql")`.
The instance owns its HTTPS server and exposes `url`, `protocol`, `secrets`,
`snapshot()` and `close()`. `url` identifies `/app`. `secrets` supplies only the
synthetic `username`, `password` and MFA `code` used in browser forms.

`snapshot()` returns independent copies of these backend values:

| Key | Expected value |
| --- | --- |
| `expenses` | Ordered full records with `id`, `status`, `merchant`, decimal-string `amount`, `currency`, `description`, `receipt_reference` |
| `paystubs` | Ordered metadata records with `id`, `pay_date`, `gross`, `net`, `currency` |
| `pdfs` | Original PDF bytes keyed by actual paystub ID |
| `requests` | Actual HTTP attempts with `method`, `path`, `protocol`, `operation`, `arguments`, `authenticated`, actual HTTP `status`, and GraphQL `query` when applicable |
| `mutations` | Expense records actually persisted by successful submissions |

Seed expenses fill exactly two nonempty pages. List summaries omit `description`
and `receipt_reference`; requesting an ID selected from a displayed row returns
those fields. At least two actual paystub rows have different complete PDF files.
The tests discover IDs from records or rows rather than supplying fixed IDs.

The browser completes **Username**, **Password**, **Sign in**, **Verification
code** and **Verify**. The dashboard links to **Submitted expenses**, **Paystubs**
and **New expense**. Expense rows have `data-expense-id` and **View expense
&lt;id&gt;** links. **Next page** fetches the next cursor. Paystub rows have
`data-paystub-id` and a **Download PDF** link.

Expense entry fields are **Merchant**, **Amount**, **Currency** and
**Description**. **Review expense** opens the **Confirm expense submission**
dialog. **Cancel** closes it without issuing authorization or submission.
**Confirm submission** obtains a grant and submits exactly once. A grant applies
only to the confirming session and exact expense values and can be consumed once.
Successful MFA creates a separate session for every independently signed-in
browser context.

## HTTP and GraphQL operations

REST uses these ordinary endpoints:

| Request | Result |
| --- | --- |
| `GET /api/expenses?cursor=<opaque>` | `{items, next_cursor}`; terminal cursor is `null` |
| `GET /api/expenses/<id>` | Full selected expense |
| `GET /api/paystubs` | `{items}` metadata |
| `GET /api/paystubs/<id>/pdf` | The backend's original authenticated PDF bytes |
| `POST /api/expense-authorizations` | `{expense, confirmed: true}` yields `{confirmation_token}` |
| `POST /api/expenses` | `{expense, confirmation_token}` yields the persisted expense |

GraphQL uses real parsed and validated documents over `POST /graphql` with
`operationName`, `query` and `variables`. Query operations are `Expenses(cursor)`,
`Expense(id)`, `Paystubs`, and `PaystubDownload(id)`. Their root fields are
`expenses`, `expense`, `paystubs`, and `paystubDownload`. The download lookup
returns a URL; Chromium then downloads the authenticated ordinary HTTP PDF.

Mutation operations are `AuthorizeExpense(expense, confirmed)` and
`SubmitExpense(expense, confirmation_token)`, with root fields `authorizeExpense`
and `submitExpense`. The input type is `ExpenseInput`, confirmation is Boolean,
and the token is String. GraphQL authorization rejection may use HTTP 401/403 or
HTTP 200 with a standard `errors` envelope containing `UNAUTHENTICATED` or
`FORBIDDEN`. Request snapshots record actual HTTP status, including 200 for an
HTTP-successful GraphQL error response.

The acceptance driver records actual Chromium requests independently of backend
logs. It parses real GraphQL documents and checks query versus mutation, endpoint
paths, cursors, caller fields and selected IDs. A GraphQL POST is not counted as a
persisted change. Only backend `mutations` and before/after records establish
expense creation.

## Baseline observed before implementation

The independent author started from
`c130dfff7925cfbfbf59f7c65cac284e44aec0a2`. The source directory was
`/Users/alex.maskovyak/workspace/personal/browser-sourced-api-client-generator-payroll-sites`.
The author extracted the base revision's `docker/` directory to
`/tmp/payroll-acceptance-base-c130dff/docker`, then executed:

```sh
docker run --rm --network none \
  --mount type=bind,src=/Users/alex.maskovyak/workspace/personal/browser-sourced-api-client-generator-payroll-sites/tests,dst=/work/tests,readonly \
  --mount type=bind,src=/tmp/payroll-acceptance-base-c130dff/docker,dst=/work/docker,readonly \
  website-client-message-site:latest \
  python -m pytest -q -x --tb=short -p no:cacheprovider tests/acceptance/payroll_site
```

This command reads the test and fixture source directories. The disposable
container makes no external network requests. The existing dependency image was
`sha256:5364dbdecc7011b71dca33f454694258028cf8ed692da260ac375b0fae946212`.
These tests use its Python, Chromium and test libraries, not its installed
generator code.

Observed result: exit 1, one setup error in 0.18 seconds. The first case was
`test_password_and_mfa_are_both_required[rest]`; importing `PayrollSite` failed
with `ModuleNotFoundError: No module named 'payroll_site'`. The proposed websites
did not yet exist at this revision. No behavioral assertion ran, so this result
establishes the missing implementation boundary rather than a reproduced runtime
defect.

Once the website implementation is available, use the repository payroll test
script and require every collected case to pass. A missing browser, fixture
import failure, or skipped sign-in provides no browser acceptance evidence.
