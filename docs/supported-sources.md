# Supported sources

[← README](../README.md)

Every source Backlot serves and every endpoint of each.

Endpoints are written relative to their service's prefix, in the spelling the vendor's own docs use.
Everything is `GET` unless a row says otherwise.

## Every source Backlot serves

Generated from `backlot/schemas/*.schema.json` and the app's own `/openapi.json` by
`scripts/gen_docs.py`. Do not edit this table by hand — run the script.

<!-- generated:sources start -->
| `source_type` | Service | URL prefix | Endpoints | Record schema | What one record is |
|---|---|---|---|---|---|
| `confluence` | Confluence | `/atlassian/wiki/rest/api` `/atlassian/wiki/api/v2` | 23 | [`confluence.schema.json`](../backlot/schemas/confluence.schema.json) | A Confluence page or blogpost. |
| `fireflies` | Fireflies | `/fireflies/graphql` | GraphQL (one endpoint, `POST` or `GET`) | [`fireflies.schema.json`](../backlot/schemas/fireflies.schema.json) | A Fireflies.ai meeting transcript. |
| `github` | GitHub | `/github` | 35 | [`github.schema.json`](../backlot/schemas/github.schema.json) | A GitHub issue, pull request, file, or the repository itself. |
| `gmail` | Gmail | `/gmail/v1` | 11 | [`gmail.schema.json`](../backlot/schemas/gmail.schema.json) | A Gmail message. |
| `google_drive` | Google Drive, Docs, Sheets, Slides | `/drive/v3` `/docs/v1` `/sheets/v4` `/slides/v1` | 24 | [`google_drive.schema.json`](../backlot/schemas/google_drive.schema.json) | A Google Drive file. |
| `hubspot` | HubSpot | `/hubspot` | 12 | [`hubspot.schema.json`](../backlot/schemas/hubspot.schema.json) | A HubSpot CRM record (contact, company, deal, ticket, note, …). |
| `jira` | Jira | `/atlassian/rest/api` | 17 | [`jira.schema.json`](../backlot/schemas/jira.schema.json) | A Jira issue. |
| `linear` | Linear | `/linear/graphql` | GraphQL (one endpoint, `POST` or `GET`) | [`linear.schema.json`](../backlot/schemas/linear.schema.json) | A Linear issue. |
| `msteams` | Microsoft Teams | `/msgraph/v1.0` | 14 | [`msteams.schema.json`](../backlot/schemas/msteams.schema.json) | A Microsoft Teams channel message. |
| `notion` | Notion | `/notion/v1` | 12 | [`notion.schema.json`](../backlot/schemas/notion.schema.json) | A Notion page or database. |
| `s3` | Amazon S3 | `/s3` | 5 | [`s3.schema.json`](../backlot/schemas/s3.schema.json) | An S3 object. |
| `slack` | Slack | `/slack/api` | 21 | [`slack.schema.json`](../backlot/schemas/slack.schema.json) | A Slack message. |
<!-- generated:sources end -->

## Per-service detail

Ordered as the table above, by `source_type`.

### Confluence — `/atlassian/wiki/rest/api` `/atlassian/wiki/api/v2`

| Endpoint | Notes |
|---|---|
| `content` | `spaceKey`, `type` (`page` or `blogpost`), `title` (the whole title, ignoring ASCII case), `status` (all content is `current`, so an empty value or one naming `current` or `any` lists it, any other value lists nothing, and `trashed` alone beside a `spaceKey` is real's 403). An unknown `spaceKey`, one the caller cannot reach and a repeated one are real's 404, and each other `type` gets real's answer (`backlot.routers.atlassian._CONTENT_TYPES`) |
| `content/{id}` | `status` and `version` (`backlot.routers.atlassian.confluence_content_get`): a `version` above the page's current one, `draft` and a `status` holding neither `current` nor `any` are real's 404s, and `historical` with no `version`, a `status` real does not fetch by `version` beside one, and a `version` that is no integer are its 400s. A lower `version` serves the current page |
| `content/{id}/child/attachment` | always the empty page: a record states no attachment |
| `content/{id}/child/comment` | `expand=body,version,space,container` |
| `content/{id}/child/page` | |
| `content/{id}/label` | |
| `content/{id}/restriction/byOperation` | |
| `contentbody/convert/async/{id}` | Invalid ids get the pattern's 400; a valid id naming no task gets 401 anonymously or 403 authenticated |
| `contentbody/convert/async/bulk/tasks` | One FAILED task per `ids` value in request order, or an empty list. No route starts conversions |
| `search` | CQL with descending textual content ID order by default, and `excerpt` in real's modes (`backlot.routers.atlassian._CQL_EXCERPT_MODES`) |
| `space` | `spaceKey` (one or more keys, any case; a key naming no space lists nothing), `type` (any case; every space is `global`, so any other value or a repeated `type` lists nothing), `status` (any case; every space is `current`, so `archived` lists nothing, an empty `status` narrows nothing, and any other value or a repeated `status` is a 400), `favourite` (the first value, trimmed, in any case, as `true`, `yes`, `on` or `1` or as `false`, `no`, `off` or `0`; no space is a favourite, so `true` lists nothing, `false` and an empty value narrow nothing, and any other value is a 400), `expand=description,permissions` |
| `space/{key}` | `expand=description,permissions` |
| `/atlassian/wiki/api/v2/pages` | `id`, `space-id`, `status`, `title` (whole title, ignoring case), `body-format` (`storage`, `atlas_doc_format` or `markdown`; `view` is a 400), `sort` (validated, ascending `id` order served), `cursor`, `limit` (default 25, max 250) |
| `/atlassian/wiki/api/v2/pages/{id}` | `body-format`: `storage`, `atlas_doc_format`, `view` or `export_view`, in any case. Without it `body` is `{}`, and so it is for the four real renders and Backlot does not (`anonymous_export_view`, `styled_view`, `editor` and `markdown`). `position` is `null`, as a corpus gives none. A blogpost's id is a 404 here |
| `/atlassian/wiki/api/v2/pages/{id}/direct-children` | `sort` (validated, ascending `id` order served), `cursor`, `limit` (default 25, max 250). Rows carry `id`, `status`, `title` and `type` (omitting `childPosition` when `position` is `null`) |
| `/atlassian/wiki/api/v2/pages/{id}/footer-comments` | `body-format` (`storage`, `atlas_doc_format` or `markdown`; omitted leaves `body` off), `status`, `sort` (validated, ascending `id` order served), `cursor`, `limit` (default 25, max 250). `resolutionStatus` is `null` |
| `/atlassian/wiki/api/v2/pages/{id}/inline-comments` | `body-format`, `status`, `resolution-status`, `sort`, `cursor`, `limit` (default 25, max 250). Always empty: a corpus states footer comments only |
| `/atlassian/wiki/api/v2/pages/{id}/attachments` | `sort`, `cursor`, `status`, `mediaType`, `filename`, `limit` (default 50, max 250). Always empty: a corpus states no attachment |
| `/atlassian/wiki/api/v2/pages/{id}/labels` | `prefix` (`my`, `team`, `global` or `system`; all labels are `global`), `sort` (validated, ascending `id` order served), `cursor`, `limit` (default 25, max 250). Missing page returns `404` `Content with id: {id} and type: page not found` |
| `/atlassian/wiki/api/v2/spaces` | `ids`, `keys` (ignoring case), `type`, `status`, `sort` (validated, ascending `id` order served), `description-format` (`plain` or `view`; without it `description` is `null`), `cursor`, `limit` (default 25, max 250) |
| `/atlassian/wiki/api/v2/spaces/{id}` | `description-format`: `plain` or `view`, in any case. Without it `description` is `{}`. `icon` is `null`, as `include-icon` is not served |
| `/atlassian/wiki/api/v2/spaces/{id}/pages` | `depth` (`all` or `root`), `status`, `title`, `body-format` (`storage`, `atlas_doc_format` or `markdown`), `sort` (validated, ascending `id` order served), `cursor`, `limit` (default 25, max 250). Missing or unreadable space returns `404` `Could not find space with id {id}` |
| `/atlassian/wiki/api/v2/blogposts` | `id`, `space-id`, `status`, `title`, `body-format` (`storage`, `atlas_doc_format` or `markdown`), `sort` (validated, ascending `id` order served), `cursor`, `limit` (default 25, max 250). Rows omit `parentType`, `parentId`, `ownerId`, `lastOwnerId` and `position` |

On `content`, `orderby` takes `title` or `history.createdDate`, optionally followed by a space and
then `asc`, `desc` or nothing. Any other value but an empty one gets real's refusal, and so does a
value it takes beside a `type` Confluence does not have
(`backlot.routers.atlassian._refuse_content_orderby`). The listing is sorted by that field before it
is paged, ascending unless the value ends with `desc`, with `title` in code-point order, and the
day's pages under a `postingDay` follow the same value.

`expand=permissions` carries the space's permission roster on either read, one entry per ACL grant
— a user grant naming that user, a group or org grant naming none — for `read`/`space`, the only
operation an ACL states.

`ari` and `base64EncodedAri` follow `type` on a page's `content/{id}`, on its rows in `content` and
`content/{id}/child/page` and on its `search` row when `expand` names something under `content.`,
and on a comment's row in `content/{id}/child/comment`. Both carry the cloud id a space read's `ari`
carries: a page's `ari` names `page/{id}` and its `base64EncodedAri` encodes `content/{id}`, and a
comment's two name `comment/{id}`.

A JSON body is the bare `application/json` on every Confluence route served. The charset Jira names
is Jira's alone.

A `HEAD` is the `GET` with the body left off, and declares the length that body would have had on
every 200 but `search`'s, and on the 406 but `search`'s. An `OPTIONS` is a 404 in the `errors` list
the 405 uses where `Accept` admits JSON, under a `+json` type it names instead, and Tomcat's 403
page where it names neither, except on `search`, which answers by `Accept` as JAX-RS does: its WADL
for `*/*`, `application/xml` or no `Accept` at all, and 204 for `application/json` or `text/html`,
naming its three methods either way. An `Accept` that admits no JSON is a 406, ahead of the
anonymous 403 and of every route's own answer but `space/{key}/permission`'s 405 and
`space/{key}/label`'s 403, which takes the 406's place in `Accept`'s shape: Tomcat's page, or
the `errors` list under a `+json` type the header names, and no body at all on `search` and the
other JAX-RS services; a 405 and a 415 take the same shapes, the page naming the methods or the
types the route takes. Where any member of `Accept` cannot be read the 406 has no body, and the
JAX-RS services, which pass a member with no `/` over, answer a header they cannot parse with a 400
in its place. A `q` named in another case (`Q=2`) that is no quality fails an answer as it is
written: a 200 is a 400 with no body, a refusal Spring raised is Tomcat's page and one the service
raised its status with no body. A path no route serves is JAX-RS's own 404 — JSON where
`application/json` is the first type `Accept` names that JSON or XML matches, ordered by `q` and
then by how specific each is, the `<status>` XML document otherwise — and a path below `space/` or
`content/`, or anything under `/wiki` outside the API mount, is the product's HTML 404 page instead;
a caller with no credential is sent from `/wiki/…` outside `/wiki/rest` to log in. A `GET` under
`/wiki/spaces/` is the web app's page instead, a stub at 200 on `text/html; charset="utf-8"`: for a
caller with a credential whatever the key, and for one with none where the path holds an encoded
slash or backslash. A method a JAX-RS path does not take is an empty 405 whose `Allow` names the
ones it does, where that was measured: `settings/lookandfeel/custom`, `user/watch/space/{key}`,
`user/watch` and `contentbody/convert`. An operation
Confluence publishes that no route here serves answers a `Content-Type` it does not take with its
415 (or, from the JAX-RS services, with Tomcat's 400 for one they cannot read), whoever the caller
is; past that it refuses a caller with no credential with a served route's 403, or from a few
services with `Current user not permitted to use Confluence`, and a caller whose credential resolves
gets the 404 an unserved path gets, or at a served route's path its 405. Every answer Confluence
itself gives carries `atl-request-id`, `atl-traceid` (the same value without its dashes),
`x-confluence-request-time`, `x-content-type-options` and `x-xss-protection`, what the content and
space services' routes answer adds the three headers that say the v1 REST API is deprecated
(`restriction/byOperation` with dates and a changelog link of its own), and what `search` answers a
`GET` or `HEAD`, but for a 401 and a refusal of its `Accept`, adds the `cache-control` and 1970
`expires` that say not to cache it.

### Fireflies — `/fireflies/graphql`

**GraphQL only**, one endpoint: a `POST` with a JSON or form body, or a `GET` with the query in its
query string and a JSON `Content-Type` or none. Apollo Server serves a form, or a `GET` with no
`Content-Type`, only beside an `apollo-require-preflight` or `x-apollo-operation-name` header, its
check that a browser preflighted the request. Fastify serves `/graphql` alone, an escaped letter in
it decoded. Any other path nginx passes on to Fastify, `/graphql` in any case, alone, before a
newline that ends it, or with a slash and anything after it, once each escape is decoded, each run
of slashes is one and the dot segments are resolved, gets Fastify's 404, or its preflight to an
`OPTIONS`; any other path gets nginx's 404 page, and one ending in a `..` that climbs past the root
nginx's 400.

Every answer past Cloudflare but nginx's 400 carries `Strict-Transport-Security`, and Fastify's add
`Access-Control-Allow-Origin: *`; an answer of Apollo Server's request pipeline carries
`Cache-Control: no-store` unless it sets its own, and the JSON Apollo Server writes ends in a
newline. Each root field a document runs a resolver for, an alias of one as one more, spends a key's
budget: 30 a minute, from the first of them, and 500 a calendar day in UTC, a Free plan's, unless
`BACKLOT_FIREFLIES_PER_MINUTE` and `BACKLOT_FIREFLIES_PER_DAY` set others. An answer that spends the
budget and serves each field carries `x-ratelimit-{limit,remaining,reset}` for `-api_burst`, for
`-api` and bare. A field past either budget is `null` beside a `too_many_requests` error, and its
answer carries `retry-after-api_burst` if the minute refused one, `retry-after-api` if the day did,
the `-api_burst` window if a field passed the minute, the `-api` window if one was served, and
`retry-after` with the bare window: the day's once the day is spent, and before, the minute's wait
beside the day's numbers, or beside the minute's limit and 0 where no field was served
(`backlot.routers.fireflies.Budget`). `BACKLOT_FIREFLIES_ENFORCE_RATE_LIMITS` turns the refusal off.

Root `Query` fields:

| Query field | Notes |
|---|---|
| `transcripts` | The documented filters, below |
| `transcript(id:)` | One meeting, with its sentences |
| `user[(id:)]` | |
| `users` | |

Offset pagination — `limit` (**1–50**) / `skip` (0–5000), refused outside those — returning a **bare
list**, not a Relay connection. The documented filters are `keyword` × `scope`
(`title`\|`sentences`\|`all`), `fromDate`/`toDate`, `host_email`, `organizers`, `participants`,
`user_id`, `mine` and `channel_id`.

Field names are snake_case, as Fireflies' own schema has them. Full introspection.

### GitHub — `/github`

| Endpoint | Notes |
|---|---|
| `search/issues` | `q`: free text over the title, the body and the comments (the conversation, review bodies and the line comments on files the caller can read), words with no space between them (`timeout-connection`) all in one of the three, + `in:title` `in:body` `in:comments` `repo:` `is:` `state:` `type:` `label:` `author:` `assignee:` `milestone:` `no:label` `no:assignee` `no:milestone`, `created:` `updated:` `closed:` with a date, month or year, `comments:` with a number, each alone or with `>` `>=` `<` `<=` or `..` (use `*` for an open end), and a `-` before `label:`, `author:`, `state:`, `created:`, `updated:`, `closed:`, `comments:`, `assignee:`, `milestone:`, `is:merged`, `is:unmerged` or `is:draft` narrowing the search as real does; `archived:` `language:` `sort:` `has:` `-no:` `-has:` `-sort:` and any other `no:` narrow nothing, and every other qualifier or form is free text; a date, number, login (each with or without a `-`), `team:`, `project:`, `status:` or `linked:` value real refuses is its 422; `search_type`: `semantic` and `hybrid` are answered as real answers them, over lexical matches |
| `search/code` | `q`: free text over a file's body and path + `repo:` `path:` `filename:` `extension:` `in:file`/`in:path` |
| `orgs/{org}` | |
| `orgs/{org}/repos` | `type`, `sort`, `direction`: real's enums and defaults, each direction as measured; `created`, `updated` and `pushed` are one derived order here |
| `orgs/{org}/teams` | |
| `user/repos` | The token's own reach. `visibility`, `sort`, `direction`; `type` and `affiliation` select on what the caller is to a repository, which a corpus does not state, and stay undeclared |
| `rate_limit` | The windows the `x-ratelimit-*` headers report, `core`, `search` and `code_search`; a read of it does not count, and it answers with no credential at the anonymous limits, the one route here that does |
| `repos/{o}/{r}` | |
| `repos/{o}/{r}/issues[/{n}]` | `state` on the listing: `open`\|`closed`\|`all`; any other value is real's 422, and the repository is checked first, so an unknown repo is the 404 instead. `sort`, `direction`: real's enums and defaults, each order as measured. `labels`: comma-separated names, all required, matched without case; the last repeated parameter is read, and commas alone or whitespace alone filter nothing. `since`: rows updated at or after the given ISO 8601 time, which is US Pacific time when it names no zone, with fractional cutoffs read as whole seconds; malformed text and an empty value are a 422, with different messages |
| `repos/{o}/{r}/issues/{n}/comments` | `since`: read as on `repos/{o}/{r}/issues`, but retaining the cutoff's fractional seconds; an empty value filters nothing, and malformed text is a 422 |
| `repos/{o}/{r}/issues/comments/{id}` | |
| `repos/{o}/{r}/pulls[/{n}]` | `state` on the listing: `open`\|`closed`\|`all`; any other value is served as `open`, which is what real does here where the issue listing refuses it. `sort`, `direction` as on issues; `long-running` orders by creation and filters nothing, as it does on the wire. A listing row omits `merged`, `mergeable`, `rebaseable`, `mergeable_state`, `merged_by`, `comments`, `review_comments`, `maintainer_can_modify`, `commits`, `additions`, `deletions` and `changed_files`, which only `pulls/{n}` carries (measured 2026-12-15, under both API versions) |
| `repos/{o}/{r}/pulls/{n}/reviews` | |
| `repos/{o}/{r}/pulls/{n}/comments` | |
| `repos/{o}/{r}/pulls/{n}/files` | |
| `repos/{o}/{r}/pulls/{n}/commits` | |
| `repos/{o}/{r}/pulls/comments/{id}` | |
| `repos/{o}/{r}/readme` | |
| `repos/{o}/{r}/readme/{dir}` | That directory's README, and the repository's own for the empty directory a trailing slash sends |
| `repos/{o}/{r}/contents[/{path}]` | A directory under `application/vnd.github.object` or `…object+json` is one object with `entries`; default JSON and raw media keep the directory array |
| `repos/{o}/{r}/git/trees/{ref}` | |
| `repos/{o}/{r}/git/blobs/{sha}` | |
| `repos/{o}/{r}/git/ref/{ref}` | Takes the ref as a trailing path, so a branch named `release/2026-03` resolves. `heads/`, `tags/` and `pull/{n}/head` or `/merge` only, and not the fully-qualified `refs/heads/…` — real 404s that here |
| `repos/{o}/{r}/branches[/{branch}]` | What a `subtype: "repo"` record states, else the default branch plus the refs the repo's pulls name; a name it omits is a 404. `protected`: selects, on the flag that record carries |
| `repos/{o}/{r}/branches/{branch}/protection` | Where a branch's `protection_url` points: real's 404 for a caller without repo-admin rights, which is every caller here |
| `repos/{o}/{r}/tags` | What a `subtype: "repo"` record states; empty for a repo that states none |
| `repos/{o}/{r}/commits/{sha}` | Takes a branch name too; a ref naming no commit is real's 422 |
| `repos/{o}/{r}/statuses/{sha}` | |
| `repos/{o}/{r}/collaborators` | |
| `repos/{o}/{r}/teams` | |

**`{o}` and `{r}` match in any case**, and every url in the answer names them as the corpus spells
them — as real does, which resolves `/repos/PSF/REQUESTS` to `psf/requests` rather than 404ing it.
A `repo:` search qualifier resolves the same way.

**Media types are honoured.** `Accept: application/vnd.github.raw` on `contents`/`readme`/`git/blobs`
returns the file's bytes; `…diff`/`…patch` on a pull returns a real unified diff / `git am` mbox; and
`…text-match+json` on `search/code` adds each hit's `text_matches` fragment. A JSON body is
`application/json; charset=utf-8`, as real's is on every route measured, except on `search/code`,
whose own 200 and 422 are the bare `application/json` real's code search backend sends; the 401
there is the gateway's answer rather than that backend's, and carries the charset.

**`X-GitHub-Api-Version` is honoured too**, in both values real currently supports: `2026-03-10`
drops `assignee` (issues and pulls) and `merge_commit_sha` (pulls), `2022-11-28` keeps them, an
unpinned request and one whose header is empty get `2022-11-28`, the spaces and tabs around a value
are trimmed (on contents and a pull's JSON, every Unicode White_Space character), any other value is
the real API's 400, and a response reports its choice in `X-GitHub-Api-Version-Selected` but on the
answers `backlot.main.echo_github_api_version` names. `search/code` is the one route that does
neither: real's code search backend does not read the header, so a pinned version there is served
whatever it says and no response from it carries the `Selected` header (measured 2026-09-06).

**An operation GitHub publishes and Backlot does not serve is refused for its credential first**: a
token that does not resolve is "Bad credentials", as on a served route, and no
`Authorization` header is the 401 "Requires authentication", as is one that carries no credential,
which is a header a tab sets apart (below) and any scheme but `Bearer`, `token` and `Basic`, each
ahead of an unsupported version's 400, where the served `/user/repos` checks the version before a
missing credential. A token that resolves, and a `Basic` value that names no token, are checked for
the version first; the token then reaches the 404 or 405 of an operation Backlot cannot run, and the
`Basic` value is the 401 a served route gives a caller with no credential, with the version echo and
the five `x-ratelimit-*`, except on the operations of
`backlot.routers.github._BASIC_NO_TOKEN_NOT_FOUND`, where it is answered as real answers it on a
repository the caller cannot see, measured on 2026-11-18 and, for the pull-request artifact,
agentic-autofix and Dependabot update operations, on 2026-12-16: the 404 with the operation's own
`documentation_url`, after the 400 for a `PATCH /repos/{owner}/{repo}` body that is not a JSON
object. The operations are those the GitHub baseline marks `missing`, but
`POST …/releases/{id}/assets`, which api.github.com does not route, and with
`artifacts/{id}/{archive_format}` taken as `zip`. `Authorization` is read as real reads it, a space
and a tab the only whitespace in it, and a tab right after the scheme sets the header apart unless a
comma follows anywhere in it: `Bearer` or `token` with nothing after it, and a `Basic` value that is
not base64, are credentials that do not resolve, though that `Basic` value is no credential in a
header a tab sets apart; a `Basic` value whose base64 holds, as its password or as its user beside
an empty password or `x-oauth-basic`, a token that resolves or one shaped like real's (`ghp_`,
`gho_`, `ghu_` or `ghs_` and 36 ASCII letters or digits) or like Backlot's (`usr-` and 20
hexadecimal digits) is that token; so is one of 40 lower-case hexadecimal digits, or one of those
four prefixes in another case and 36 ASCII letters or digits, whose "Bad credentials" carries the
five and is counted in the window a `Basic` value naming no token is counted in; and one that
holds anything else is no credential at all. On the reads real was measured serving with no
credential (`backlot.routers.github._READS_REAL_SERVES_WITHOUT_A_CREDENTIAL`, `GET /zen` and the
archive reads among them), a `Bearer` or `token` credential after a tab that does not resolve is
"Bad credentials" with the five rather than "Requires authentication", counted on each but the
archive reads (2026-11-10, 2026-11-15 and 2026-11-16).

**Every response carries the five `x-ratelimit-*` headers** real puts on every answer its API gives,
the errors included: `limit` at real's numbers (60 an hour for a caller with no credential, 5000 for
a token, 30 and 10 for `search` and `code_search`, 500 for `webhook_deliveries`, which a token's
operations on a repository's or an organization's webhooks count against, and 60 for
`mission_control`, which a token's repository task creation and pull agent-merge writes count
against), `remaining` and `used` counted per credential and per resource, `reset` the second that
window closes, `resource` the one the request counted against. `core` measures an hour and the other
four a minute, as real's do. A window that runs out is refused, 403, with `used` pinned at `limit`
across the five headers, ahead of the API version check, the 401 a route that needs a credential
answers a caller without one, and routing alike, for a caller with no credential (measured against
api.github.com 2026-09-17 and 2026-09-22) and for a token (2026-09-23) alike; a bearer that does not
resolve still gets its own 401, window spent or not (2026-09-23), when a space follows its scheme:
in a header a tab sets apart (see the paragraph above) it is counted in the window real shares among
the `Authorization` values it cannot parse, and refused once that window is spent (2026-10-14); the
two `Basic` shapes the paragraph above counts in that window get their own 401 once it is spent, as
with it fresh, when a space follows the scheme (2026-10-26). The refused request is not itself
counted, which is why `used` holds at `limit` rather than climbing past it. The body differs by
caller: two members (`message`, `documentation_url`) with no `Authorization`, three (`status`
besides) for a token, each with its own `documentation_url`, and three for an `Authorization` real
cannot parse, the anonymous sentence followed by the token's, with the token's `documentation_url`
but for a `Basic` value naming no token after a space, which names a third page (2026-10-26 and
2026-10-28). Such a value has a `code_search` window of its own at `limit: 0`, so code search
answers a `Basic` value naming no token with that 403 at once (2026-10-26).
`BACKLOT_GITHUB_ENFORCE_RATE_LIMITS` turns the refusal off (see
[configuration](configuration.md#github)). `GET /rate_limit` reports the same windows, does not
count, and is never refused — the one route a client reads its way out of a spent window with, but
not out of `search` for a caller with no `Authorization`, which it reports unused whatever that
address has searched, even after its searches have spent the window and been refused (2026-11-02);
`/rate_limit/` asked with no `Authorization` header is a plain-text `404 Not Found` that carries
none of the five and counts nowhere, spent window or not (2026-09-23). Four answers carry none of
the five and count nowhere, as real's do not: a credential that does not resolve, unless a tab sets
its header apart or it is one of the two `Basic` shapes the paragraph above counts, a path real does
not route asked by a caller that sent one, and, on an operation Backlot does not serve, the 401 for
an `Authorization` that carries no credential and the 401 for none at all on a `PATCH`, `PUT` or
`DELETE` (measured 2026-09-10, 2026-09-21, 2026-10-14 and 2026-10-16). A `%00` in a name a route
reads, an owner, a repository, a login, an organization, a number, a ref, a blob's sha or a contents
path, is an empty 400 that carries the five and counts, ahead of the API version, of the 401 for no
credential and of the 404 for a name nothing holds; a credential that does not resolve and a route
that asks a caller for a credential first keep their own 401, a `%00` in a segment a route spells
out is the 404 of a path no route matches, and a `Basic` value naming no token gets the 400 with
none of the five (measured 2026-11-07). Of the operations Backlot does not serve,
`GET /users/{username}` and its `repos` are answered so; the rest answer a caller with no credential
the 401 that asks for one, and a token that resolves or a `Basic` value naming no token the 400.

**Every response carries an `x-github-request-id`**, as real's do, code search's and the refusals
answered before a route runs included: five uppercase hex fields joined by colons, the last being
the second the request arrived (measured 2026-09-22, 2026-09-23 and 2026-10-18), and a token's
spent-window 403 quotes it and that second in its `message`. The front door's 400 for a raw byte in
the request target (2026-10-23), its JSON 414 for a target of 8,192 bytes or more (8,174 on code
search), its 414 and 431 for a head that has not ended by its 68,552nd byte, and its 400 page for a
0x00 in a header value, a blank or `identity` `Transfer-Encoding` and an LF in the request target
(2026-10-29) carry neither it nor the five `x-ratelimit-*`, on real as here. Its empty 400 for
another control byte in a header value, from a request that sends no `Authorization`, carries the id
with neither the five nor a `Date` (2026-10-29), on real as here. Real's `Date` is the second its
answer left, the id's or up to two past it (2026-10-19); Backlot's is read from the clock when the
answer starts, so it is the id's or a later one. `backlot serve` turns uvicorn's own `Date` off for
it; a server started with `uvicorn` itself needs `--no-date-header`, or it sends two.

An issue body and a pull body are the two distinct field sets real serves — a pull carries `_links`
and its `*_url` siblings and none of the issue-only fields, `pull_request` included. A repository
carries a URL template for each sub-resource Backlot actually serves, and none for the ones it
doesn't: following a link is supposed to reach something. The `{owner}` segment is validated against
the served org and 404s otherwise, as GitHub does.

A pull's changed-file list comes from its corpus `changed_paths` when declared and is chosen
deterministically otherwise; either way the hunks are derived from each file's own snapshot, so the
diff applies with real `git` and `additions`/`deletions`/`changed_files` agree with `/files`. A
comment carrying a `path` is served as a line-anchored review comment, kept apart from the
conversation as GitHub keeps them.

Code search answers one hit per `(repo, path)` — the head snapshot's — because real indexes the
default branch only; an older snapshot stays reachable at `contents/{path}?ref=` and
`git/blobs/{sha}`. Both searches page with an RFC5988 `Link`, as every listing on this surface does.

### Gmail — `/gmail/v1`

| Endpoint | Notes |
|---|---|
| `users/{u}/messages` | `q`: free text / `from:` `to:` `subject:` `after:` `before:` `newer_than:` `older_than:` `label:` `has:attachment` |
| `users/{u}/messages/{id}` | `format=full\|metadata\|minimal`, `metadataHeaders` |
| `users/{u}/messages/{id}/attachments/{id}` | |
| `users/{u}/drafts` | Messages labelled `DRAFT`, newest first. Supports `q`, `maxResults`, `pageToken` and `includeSpamTrash`. |
| `users/{u}/drafts/{id}` | A stable draft id derived from the message id, with the message in `full`, `metadata`, `minimal` or `raw` format. |
| `users/{u}/threads` | `q`, as above |
| `users/{u}/threads/{id}` | `format`, `metadataHeaders`, as above |
| `users/{u}/labels[/{id}]` | |
| `users/{u}/profile` | |
| `users/{u}/history` | `startHistoryId` of the `historyId` every read serves, or the one after it, answers that nothing changed; any other below 2^63 is the 404 a client answers with a full sync |

Message and thread ids are Gmail-shaped — 16 lowercase hex under 2^63, sharing one id space as the
real API does — and map back to the corpus document; an id the real API could not parse is refused
the same way. On both listings a `pageToken` that does not parse is real's 400 `Invalid pageToken`
and an empty one is the first page, refused where each listing refuses it beside `maxResults`
(`backlot.routers.google._gmail_page`). A credential, a `HEAD` and a trailing slash are answered as
on Drive, in the section below. A user's token is held to its own mailbox, `me` in any case or its
own address: another address is the 403 `Delegation denied for <the caller's own address>`, and a
`userId` without text on both sides of an `@` the 403
`Invalid user id specified in request/Delegation denied`, as on real, which also answers the second
to some shapes with text on both sides (`a@b`, `a@b@c`;
`backlot.routers.google._refuse_another_mailbox` lists those measured, and the refusals that come
before both and after them). The admin token reads any mailbox. Measured against the live Gmail API
on 2026-10-11 and 2026-10-12.

### Google Drive, Docs, Sheets, Slides — `/drive/v3` `/docs/v1` `/sheets/v4` `/slides/v1`

One `source_type` (`google_drive`) across four prefixes.

| Endpoint | Notes |
|---|---|
| `/drive/v3/files` | `q`, parsed as the reference's grammar (`and`, `or`, `not`, parentheses, `\'` inside a value): `name` and `mimeType` with `contains`/`=`/`!=`, `fullText contains`, `modifiedTime`, `createdTime` and `viewedByMeTime` with `<`/`<=`/`=`/`!=`/`>`/`>=`, `trashed` and `starred`, each alone meaning `= true`, `sharedWithMe` as `= true` alone and never under a `not`, `… in parents` incl. `'root'`, `… in owners`, `… in writers` and `… in readers` (`writers` the owner, `readers` the owner and each user and group the file is shared with), `visibility` with `=`/`!=` (`anyoneWithLink` for a file shared with the organization, `limited` otherwise); nothing is viewed or starred. A parent id that names no file or folder the token can read is a 404, even under `or` or `not`; an existing non-folder file and `appDataFolder` have no children, and `root` is read in any ASCII case. A term Backlot cannot evaluate is a 400 on `q`, never a silently unfiltered listing, and so are a `q` of white space alone and a `not` straight before another. `orderBy`: the eleven keys the reference lists, each with or without ` asc` or ` desc`; `name_natural` as an English-language account lists it, in ICU's root collation as Python's `unicodedata` and a few tables give it (`backlot.collation` says where they sort otherwise), `recency` newest first whichever way, and files a key ties newest modification first. `fields` projection, validated |
| `/drive/v3/files/{id}` | `fields` |
| `/drive/v3/files/{id}/export` | |
| `/drive/v3/files/{id}/permissions` | `fields`, validated and applied to the list and its entries |
| `/drive/v3/drives` | `q`, as a member who is not the domain's administrator may send it: `name` with `contains`/`=`/`!=`/`<`/`<=`/`>`/`>=` and `hidden` with `=`/`!=` or alone; any other term is a 400. `fields`, validated and applied to the list and its entries |
| `/drive/v3/about` | `fields` **required**, as in real Google Drive; `storageQuota` is measured from the caller's visible corpus |
| `/docs/v1/documents/{id}` | `body.content` with each element's indices in UTF-16 code units (a `startIndex` of 0 left out, as real leaves it out), each paragraph's `paragraphStyle`, `bullet` and each run's `textStyle`, footnote references numbered by place and page breaks, the `headers`, `footers` and `footnotes`, the `documentStyle` and `namedStyles` of a document `documents.create` makes, tables with an index at each one's start, row, cell and end, and the `lists` and `namedRanges`; flat as the first tab, or as every tab and its child tabs under `includeTabsContent=true` |
| `POST /docs/v1/documents` | `documents.create`: a blank Doc at the creator's My Drive root, visible to them alone, titled as the body or the `title` query parameter states; the rest of the `Document` it states is checked as real checks it and dropped |
| `POST /docs/v1/documents/{id}:batchUpdate` | `insertText`, `deleteContentRange` and `replaceAllText`; `updateTextStyle` and `updateParagraphStyle`; `createParagraphBullets` and `deleteParagraphBullets`; `createNamedRange`, `deleteNamedRange` and `replaceNamedRangeContent`; `insertTable`, `insertTableRow`, `insertTableColumn`, `deleteTableRow` and `deleteTableColumn`; `mergeTableCells`, `unmergeTableCells`, `pinTableHeaderRows`, `updateTableCellStyle`, `updateTableRowStyle` and `updateTableColumnProperties`; `insertSectionBreak`, `updateSectionStyle`, `updateDocumentStyle` and `updateNamedStyle`; `createHeader`, `createFooter`, `createFootnote`, `deleteHeader`, `deleteFooter` and `insertPageBreak`; `addDocumentTab`, `deleteTab` and `updateDocumentTabProperties`. Each is applied to the Doc the ones before it left, in the tab and header, footer or footnote it names, and all of them or none kept, styled as real styles them; `requiredRevisionId` and `targetRevisionId`. A request naming a suggestion, a comment, a dropdown or an image is refused as real refuses an id naming nothing, and any other request kind is a 400 naming it |
| `/sheets/v4/spreadsheets/{id}` | One entry per sheet, with its own `sheetId`, `index`, `title` and `gridProperties`. Structure only — cells need `includeGridData=true`, as in real Sheets. `ranges` filters the `sheets` array itself, and gives a sheet one `data` block per range that touches it |
| `/sheets/v4/spreadsheets/{id}/values/{range}` | A1 ranges incl. `Summary!A1:B2`, `A:A`, `1:3`, `A2:B`, a bare sheet name quoted or not, an empty one before the bang (`!A1` is the first sheet), and R1C1 — absolute (`R1C1:R2C2`) and bracketed offsets from A1 (`R[1]C[1]`), echoed as the A1 equivalent, with real's reversed-range rule. Any sheet in the workbook, matched case-insensitively; an unqualified range answers from the sheet at index 0. `majorDimension`, `valueRenderOption` |
| `/sheets/v4/spreadsheets/{id}/values:batchGet` | As above; one unparseable range fails the whole call |
| `/sheets/v4/spreadsheets/{id}:getByDataFilter` | The same read addressed by `DataFilter` (an `a1Range`, a `gridRange` or a `developerMetadataLookup`) instead of `ranges`. A read, over POST because the filters do not fit in a query string; no filter means every sheet, and so do lookups alone, since a corpus states no developer metadata for one to match. Two filters covering the same cells get a single `data` block |
| `/sheets/v4/spreadsheets/{id}/values:batchGetByDataFilter` | Likewise for values. Each entry carries the filters that selected it, echoed as the proto real read, filters whose answers name the same range sharing one entry, and the entries come back ordered by where each range starts rather than as sent. A `gridRange` with no cells answers `#REF!`, and a lookup no entry |
| `PUT /sheets/v4/spreadsheets/{id}/values/{range}` | `values.update`: `valueInputOption` `RAW` or `USER_ENTERED`, the latter read the way the Sheets UI reads typing, with the number format it infers. `includeValuesInResponse` and its two render options |
| `POST /sheets/v4/spreadsheets/{id}/values/{range}:append` | `values.append`: below the table the range finds, `insertDataOption` `OVERWRITE` or `INSERT_ROWS` |
| `POST /sheets/v4/spreadsheets/{id}/values/{range}:clear` | `values.clear`: values go, formats stay |
| `POST /sheets/v4/spreadsheets/{id}/values:batchUpdate`, `values:batchClear` | Every entry checked before any is written; an option the body leaves unset is read from the query |
| `POST /sheets/v4/spreadsheets/{id}/values:batchUpdateByDataFilter`, `values:batchClearByDataFilter` | The same, each range named by a `DataFilter`, and what a filter matches is a bound on what is written |
| `POST /sheets/v4/spreadsheets` | `spreadsheets.create`: a workbook at the creator's My Drive root, visible to them alone, with the sheets, cells, number formats, `locale`, `timeZone` and `autoRecalc` the request states |
| `POST /sheets/v4/spreadsheets/{id}/sheets/{sheetId}:copyTo` | Into a workbook the caller may write, titled in that workbook's language |
| `/slides/v1/presentations/{id}` | |

The three editor APIs serve native-doc content for editor-aware clients, read structurally instead
of via Google Drive export.

Only a file's owner may write it: every grant a corpus states makes a reader, and a reader's
write is real's 403. A write lands in a per-server overlay and the corpus file is never
written; [Writes, and where they go](write-overlay.md) covers what a read then sees, what is not
modelled, and how to read the overlay back and reset it.

Folders are files here: they match `mimeType='…folder'`, project, sort and resolve permissions like
stored rows. A trashed file is listed to its owner with the rest unless `q` leaves it out with
`trashed = false`, and to no other user; the admin token lists them all.

A spreadsheet has two shapes, and the corpus record picks which. A record that states `sheets` is a
real workbook: named sheets over a 2D grid whose cells keep the type the corpus gave them, so
`valueRenderOption=UNFORMATTED_VALUE` answers a JSON number where `FORMATTED_VALUE` answers a
string. A record that states only `content` keeps the older reading — one sheet, each stored **line**
held in a single cell verbatim, with Backlot picking no column delimiter, so splitting (CSV, pipes,
…) stays the corpus owner's decision. Either way `files.export` and the Sheets API describe the same
cells.

A document has two shapes in the same way. A record that states `paragraphs` gives each paragraph
its named style and its runs bold, italic, underlined, struck through or linked, its footnotes and
page breaks, and its header and footer, or states `tabs`, each holding all of that and its child
tabs; its `content` is the text Drive's full-text search reads, its tab titles, headers, footers and
footnotes with the bodies, one line per paragraph. A record that states only `content` is one plain
paragraph per line of it. Either way `files.export` renders a document's text formats from those
paragraphs as real does, without its title: every tab one after another, `text/plain` as a
byte-order mark and one line per paragraph, joined by CRLF, with the first tab's header and footer,
a line of underscores for a page break and the footnotes numbered across the tabs, and
`text/markdown` and `text/x-markdown` with its named styles as `#` headings, its bold, italic,
strikethrough and links in Markdown, in the order real writes their delimiters, which does not
always nest, and its footnotes as `[^n]`. A document's other formats serve its title and `content`,
not the file real makes. Reading a file of the wrong type through any of the three editor APIs is
refused, as real Google does, not reinterpreted.

Google's front end reads a request ahead of the API, and Backlot answers what it refuses as it does.
A `GET` or `HEAD` whose `Content-Length` is past 0 is its `400` HTML page, with no body on a `HEAD`.
On the five APIs' paths, a request body under a `Content-Encoding` other than `gzip` or `identity`
is its `415` where the API serves the request; on Docs, Sheets and Slides a request no route serves
is a `415` with no body, and on Drive and Gmail it is the host's `404` page. A body under `gzip`
reaches the API decompressed when it is one whole gzip member, and one that decompresses past
134,217,728 bytes is a `400`.

#### OAuth and batch

Two more Google-shaped routes, both at the **server root** rather than under the prefixes above,
because that is where Google puts them.

| Endpoint | Notes |
|---|---|
| `POST /oauth2/token` | Turns a Google-style client credential into a bearer token the rest of Backlot already understands. Two grants: `refresh_token`, where the refresh token *is* the user's token from `/_meta/users`, and a signed service-account JWT assertion, whose `sub` claim selects the impersonated user under domain-wide delegation. A bare service account with no `sub` resolves to the admin/service identity. Expiry is cosmetic — a re-refresh returns the same token, so a long crawl never breaks |
| `POST /batch`, `POST /batch/{api}/{version}` | Google's `multipart/mixed` batch envelope: each part is an `application/http` sub-request, answered in order with `Content-ID: <p0>` returned as `Content-ID: <response-p0>`. The outer credential applies to any sub-request that does not carry its own, as real Google does. As in real's Drive batch, each parameter in the query of `/batch/drive/{version}` applies to every part that does not name it, and one with no name (`=x`) or a `$.xgafv` other than `1` or `2` is a 400 for the whole batch, whatever its body. As in real's Drive batch too, a Drive download (`files.export` with no `alt`, an empty one or `alt=media`, or `files.get` with `alt=media`) is a 302 to the same path under `/download`, which this server does not serve, after `$.xgafv` and after any credential on the part (a part with none, on it or on the batch, is redirected too), unless its query or the batch's names a token, which is the 400 of a download sent on its own, and ahead of `callback` and the typed, lookup, `fields` and `mimeType` refusals; as in real's Sheets batch, a Sheets read is 501 `UNIMPLEMENTED` |

`/batch/drive/v3` and `/batch/gmail/v1` return a 404 for each part outside Drive and Gmail,
respectively. Other parts in the same batch still run. The shared `/batch` dispatches parts
against the whole app because several Google APIs use that same path on different hosts.

**`$.xgafv` is honoured on every Google route**, the way real declares it: a system parameter at
the top of the discovery document, which every method takes, rather than one a few methods list.
What it selects is the legacy `errors[]` array, and the three families answer it three ways. Docs,
Sheets and Slides opt in — `1` adds the array, `2` and an absent value leave it off. Gmail opts
out — the array is there unless `2` turns it off. Drive carries it whatever the value says. A
success body is the same under all of them. A value other than `1` or `2` is refused before
anything else is read, ahead of a bad token or an unparseable range, with real's sentence
`Invalid query parameters. Invalid value '…' for system query parameter : $.xgafv`. Inside the
array the entry follows the error: a typed value the proto layer refuses (an enum, a bool, an
int32), an unknown member in a JSON body and a JSON body that is not an object are `reason: invalid`
and carry no `domain`; under `domain: global`, a body the JSON parser refuses in its own words is
`parseError`, an Office file read as a native document `failedPrecondition`, a data-filter read's
500 `backendError` and everything else `badRequest`; and a missing credential is the short
`Login Required.` at `location: Authorization`, which Gmail shows by default where the editor
families show it only at `1`. Measured against the live Sheets, Docs and Drive APIs on 2026-09-12,
against Slides and Gmail on 2026-09-14 through the errors a request with no Authorization header
reaches, and against the Sheets data-filter POSTs on 2026-09-22, their bodies' refusals and 500 on
2026-10-04.

**Every Google error body is rendered the way real renders one** — two spaces deep with a trailing
newline whatever `prettyPrint` says, `application/json; charset=UTF-8`, and the 209 characters
real escapes written as `\uXXXX` — `<` and `>` among them, the C0 and C1 controls, the line and
paragraph separators, and the format characters as Unicode 4.0 drew that category, while letters,
emoji, NBSP, `&` and `'` stay as they are. `callback` turns one into JSONP: HTTP **200** with
`text/javascript; charset=UTF-8` and the body inside `// API callback\ncb({…}\n);`, which is what
lets a page loading the answer through a `<script>` element reach its error branch rather than
`onerror`. On an ordinary read, a name that cannot be a JavaScript one is refused with real's own
sentence — `only alphabet, number, '_', '$', '.', '[' and ']' are allowed` — ahead of a bad token, a
missing credential, an unparseable range and a mistyped `fields` mask, though `$.xgafv` is refused
ahead of it and an `alt` naming a format other than `json` suppresses the wrap altogether — the
format is matched without regard to case and an empty `alt=` names none, so `alt=JSON`, `alt=Json`
and `alt=` each ask for the JSON the default serves rather than for a format of their own. An empty
`callback=` is no callback, and a POST ignores the parameter outright, one read as the GET it names
in `X-HTTP-Method-Override` included, as real does, since JSONP is what a `<script>` element fetches
and a `<script>` element issues a GET. A Drive download — an export with no `alt` or with
`alt=media`, or a `files.get` with `alt=media` — is not JSONP at all: a `callback` there is never
wrapped, is ignored when the download succeeds, and turns every other answer into 503
`Backend Error` under `text/javascript; charset=UTF-8` with a body of real's own (the `errors[]`
entry inline and no trailing newline), while a name that cannot be called is that 503 even where the
download would have succeeded. A missing credential on one names the missing API key rather than the
unregistered caller, and only after the download's `mimeType` and typed-parameter checks, so the
order a byte-stream read answers in is `$.xgafv`, a credential that does not resolve, a token named
in the query, the `callback`, the parameters, then that 403, or a 401 of the download server's own
for a header that is no credential. Inside a batch a download is a 302 instead where neither its
query nor the batch's names a token (the `/batch` row above). A SUCCESS body is wrapped and indented
on the `/sheets/v4` routes only; the other four families honour `callback` on their errors and not
yet on their 200s. Measured against the live Sheets, Docs, Drive, Gmail and Slides APIs on
2026-09-15, 2026-09-16 and 2026-09-17: the wrap, the indent and the charset first, the suppression
across the four non-Sheets families next, and the escape set and the case-insensitive `alt` last;
the download refusals on 2026-10-04, 2026-10-05, 2026-10-07 and 2026-10-08, and a token named in the
query on 2026-10-13.

**An `alt` other than `json`, `media` or `proto` is a 400** on all five families, ahead of the
credential. `alt=media` is a 400 behind it on Sheets, Drive's `files.list`, a Docs read, a Slides
read and Gmail's `profile`, `messages.list` and `labels.list`, which serve no bytes; on the other
JSON reads it is served. Measured against the five live APIs between 2026-09-22 and 2026-10-31.
`alt=json;enum-encoding=int` is read as `json`, and enums keep their names where real gives their
numbers, measured on Drive, Docs and Sheets on 2026-12-30.

**A repeated query parameter is read from the end real reads it from**, which is the first for some
parameters and the last for others. The first repeat decides `fields`, `q`, `pageSize`, `pageToken`
and `orderBy` on Drive's `files.list`, `pageSize` and `pageToken` on `permissions.list`, `pageToken`
on `drives.list`, `fields` on `files.get` and `about`, and `mimeType` on `files.export`, and on
Sheets `fields` and `prettyPrint`, as it decides `callback` and `alt`; the last decides `$.xgafv`,
`majorDimension`, `valueRenderOption`, `includeGridData` and Gmail's `pageToken`. An empty first
repeat is read as the empty value, not skipped. Gmail's `q` is read here from the last, and which
end real reads is unmeasured; `maxResults` is parsed in every repeat and read from the last
(`backlot.routers.google._gmail_page`). On a Sheets success, `prettyPrint` is compact at
`false` and `0` and at none of the eighteen other spellings measured, `FALSE`, `no` and `f` among
them. Measured against the live Drive, Sheets and Gmail APIs, each pair sent both ways round:
`callback`, `alt` and the Sheets `$.xgafv` between 2026-09-15 and 2026-09-17, `includeGridData` and
the Gmail `$.xgafv` on 2026-09-22, `pageToken` on the other two Drive listings on 2026-10-05 and
2026-10-07, `pageSize` on `permissions.list` on 2026-10-08, Gmail's `pageToken` on 2026-10-09, and
the rest on 2026-09-23.

**A typed query parameter is parsed in every repeat, and every value it cannot read is refused in
one 400**: the message joins theirs with newlines and `details` carries a `google.rpc.BadRequest`
field violation for each, a parameter's repeats together and in query order, on Sheets'
`majorDimension`, `valueRenderOption`, `dateTimeRenderOption`, `includeGridData` and
`excludeTablesInBandedRanges`, Drive's `pageSize`, the booleans each served Drive method declares
(`supportsAllDrives`, `includeItemsFromAllDrives`, `acknowledgeAbuse`, `useDomainAdminAccess` and
the two deprecated team-drive ones) and Gmail's `maxResults` alike, and a Sheets data-filter body's
values carry the same `details`. A typed refusal comes after the credential check and before the
file or spreadsheet is looked up. On Drive's `files.list`, one `pageSize` outside 1-1000 is refused
with the range sentence (1-100 on `permissions.list` and `drives.list`), while a repeated one is
read from the first and never range-checked; a `pageToken` it did not issue is 400 `Invalid Value`;
and the refusals come in the order `pageSize`, a `fields` ending in a comma, `orderBy`, `q`, an
`orderBy` beside a `fullText` term in `q` (403 `forbidden`), `pageToken`, `fields`, an `orderBy`
naming `starred` after another key being real's 500 `Internal Error` between `pageToken` and
`fields`. `drives.list` issues no `nextPageToken` and refuses every non-empty `pageToken` with that
400, after the typed and range refusals, a `fields` ending in a comma and a `q` it does not take,
and ahead of the `useDomainAdminAccess=true` refusal. `permissions.list` pages in the order of its
unpaged list and issues a `nextPageToken` that only the file it pages takes back. After its typed
and range refusals and a `fields` ending in a comma, it refuses in the order an empty `pageToken`
(403 `pageTokenExpired`) or one it did not issue (that 400), two or more `pageSize` values whose
first is outside 1-100 (500 `Unknown Error.`), `useDomainAdminAccess=true`, a file it cannot find,
and a token issued for another file (403 `pageTokenExpired`). A `fields` of spaces and tabs alone on
`files.list`, `files.get`, `permissions.list` or `drives.list` answers `{}`. `files.export` refuses
a format the file's type does not export to, the empty `mimeType=` among them, with
`The requested conversion is not supported.`, matching the format without regard to case, refuses an
absent `mimeType` ahead of looking the file up, and serves an export under the `mimeType` exactly as
sent, with no `charset`. Measured against the live Drive and Sheets APIs on 2026-09-23, the
`fullText` 403 on 2026-10-05 and 2026-10-07, the `starred` 500 on 2026-10-04 and 2026-10-07, the
`pageToken` of `permissions.list` and `drives.list` on 2026-10-04, 2026-10-05 and 2026-10-07, the
paging of `permissions.list` on 2026-10-05 and 2026-10-08, and the export's `Content-Type` on
2026-09-30.

**Four Drive flags spelled `true`, in any case, run a check of their own**, where `1`, `t` and `yes`
parse as true and run none. `includeItemsFromAllDrives` or `includeTeamDriveItems` on `files.list`
without `supportsAllDrives` or `supportsTeamDrives` spelled the same way is 403
`supportsTeamDrivesRequired`, between the `orderBy` and `q` refusals. `acknowledgeAbuse` on a
`files.get` that downloads nothing is 403 `invalidAbuseAcknowledgment`, before the file is looked
up, and inside a batch only on its one part that is not a download. `useDomainAdminAccess`, since
every caller here is a Workspace member and none is its domain's administrator, is 404
`File not found` on `permissions.list` and 403 `noListTeamDrivesAdministratorPrivilege` on
`drives.list`. Each flag is read from its first repeat. Measured against the live Drive API as such
a member on 2026-10-06, on its own and in a batch.

**A Sheets read enum is taken by its name in any ASCII case, with `-` for `_`, or by the number the
name has**, in the query string and in a data-filter body alike, and `DIMENSION_UNSPECIFIED` reads
as `ROWS`. A data-filter body is written into the request message the way real's proto writer
writes it: every value it cannot convert and every name the request message lacks is refused in one
400, each named by its proto path where it has one. Measured against the live Sheets API on
2026-10-04, and a non-ASCII letter's case on 2026-10-05.

**A credential in `Authorization` is `Bearer` or `OAuth`, spelt so, and a space before the token**,
a token a space, a tab or a comma ends, or a closing `"` where it opens with one: `Bearer <t> x`,
`Bearer <t>,x` and `Bearer "<t>"` are served, `Bearer<t>` names no token, so is a bad token unless
the query names one, which is then the token (below), and `bearer <t>`, `token <t>`, `Basic …` and a
bare `Bearer` are no credential in the header. With none in the header or the query, a request is
answered by its operation rather than its family: an unregistered caller's 403 on an operation that
takes API keys too (Drive's file and comment reads among them, and the three Sheets reads), a
missing credential's 401 on the rest, and on a download the missing API key's 403 with no
`Authorization` header, the download server's 401 with one that is no credential. Each of the front
end's 401s carries `WWW-Authenticate: Bearer realm="https://accounts.google.com/"`, with
`error="invalid_token"` for a token that does not resolve, and the download server's names the realm
without its trailing slash. An operation the two Google baselines acknowledge as `missing_operation`
is refused the same way, after `$.xgafv` and `callback`, and a caller whose credential resolves gets
the 404 or 405 its path gets. One of those operations, a revision read, is not answered as a
download with `alt=media`: with no `Authorization`, an empty one or `Basic …` it is the missing
credential's 401. Measured against the live Drive, Gmail, Sheets, Docs and Slides APIs on
2026-10-11, and the revision read on 2026-10-14.

**A token in the query is read where the header leaves room for it**, under `access_token`,
`bearer_token` or `oauth_token`: behind no header, behind one that is no credential, and behind a
scheme run into its token (`Bearer<t>`), where a scheme with a space after it, whether or not it
names a token, and a bare `Bearer` or `OAuth` keep the query out. Taken in that order, the first of
those names the query carries is a gate whose first value has to start `ya29.` or `1/`, as Google's
own tokens do, and the last carries the token; behind a run-in scheme there is no gate. So behind no
header, or one that is no credential, a token Backlot issues (`usr-…`, or the default
`admin-service-token`) alone in the query is no credential, on the real APIs as here
(`backlot.routers.google._query_credential`). Inside a batch a part reads each of those names from
its own query where it carries it and from the batch's where it does not. `access_token` and
`oauth_token` are declared on every Drive, Gmail, Docs, Sheets and Slides operation, as real's
discovery documents declare them; `bearer_token` is read but not declared, as they do not declare
it. A byte-stream read refuses any of those names, in any case, with real's 400
`OAuth token was passed in the query parameter…`, after the 401 a token read from the query answers
when it does not resolve; the unserved revision read with `alt=media` and an empty `access_token` is
the missing credential's 401 instead. Measured against the live Drive and Gmail APIs on 2026-10-13,
and the batch's names beside a part's and the revision read on 2026-10-14.

**A `HEAD` on Drive or Gmail is the `GET` with the body left off**, status for status, and declares
a `content-length` only on a download's 200, where it is the length of the bytes the `GET` serves;
every other answer declares none, as real's chunked answers do. `callback` does not reach a `HEAD`
but as the 503 a download answers beside an uncallable name. A `HEAD` on Docs, Sheets or Slides is
the host's 400 with an empty `text/html; charset=utf-8` body, ahead of the credential and of
`$.xgafv`; real Sheets answers some `HEAD`s with its HTML 404 page instead, which is not modelled
(`backlot.errors.google.head_refusal`). Trailing slashes are not part of a path on any of the five
families — `files/`, `labels///` and `spreadsheets/{id}/` each answer what the path without them
answers — while a doubled slash mid-path is kept, as a segment no route matches. Measured against
the live Drive, Gmail, Sheets, Docs and Slides APIs on 2026-10-11.

### HubSpot — `/hubspot/crm/v3` `/hubspot/crm/v4` `/hubspot/account-info/v3`

| Endpoint | Notes |
|---|---|
| `v3/objects/{objectType}` | `limit` max 100, `after`, `properties`, `archived` |
| `v3/objects/{objectType}/{id}` | Contacts also accept `idProperty=email` or `hs_additional_emails` to read by email |
| `POST v3/objects/{objectType}/search` | `filterGroups` OR-ed, `filters` AND-ed, 13 operators over any property; `limit` max 200, `after` an offset, the two at most 10,000 together |
| `POST v3/objects/{objectType}/batch/read` | Contacts support `idProperty=email` or `hs_additional_emails` by primary email; `hs_object_id` by record id |
| `v4/objects/{type}/{id}/associations/{toType}` | |
| `v3/owners` | `limit` max 500, `after`, `email`, `archived` |
| `v3/owners/{ownerId}` | `idProperty` selects `id` or `userId`; `archived` |
| `v3/properties/{objectType}` | `properties`, `archived`, `dataSensitivity` |
| `POST v3/lists/search` | `query`, `processingTypes`, `listIds`, `objectTypeId`, `count` max 500, `offset` |
| `v3/lists/{listId}/memberships` | `limit` max 250, `after`, `before` |
| `account-info/v3/details` | |

The CRM API is polymorphic over `{objectType}`, so the object, association and property reads work
across every object type rather than there being a set per type.

Owners, property definitions and lists are read off the corpus's records. An owner is an author of
records, and its id is the smallest all-digit `hubspot_owner_id` those records state, or one
derived from the address where they state none. A property is any name a record of the type holds,
typed by its values and served as a custom property labelled by its name, since a corpus does not
say which properties HubSpot defines. That holds for a name HubSpot defines too: real serves
`email`, `firstname` and `lastname` labelled `Email`, `First Name` and `Last Name` in
`contactinformation`, with `hubspotDefined` and a read-only definition, where Backlot serves them as
custom ones. A list is a name in a record's `lists`, served as a MANUAL list of that record's type;
a member's `membershipTimestamp` is the record's creation time. Owners are served to every key, as
HubSpot serves them; properties and lists show a key only what the records it can read hold. The
account's details describe one standard portal on UTC and USD. The account details, owners and
properties reads were measured against api.hubapi.com on 2026-12-14; the two list routes follow
HubSpot's published document and have not been measured.

A keyed answer carries `x-hubspot-ratelimit-daily` and `-daily-remaining`, counted per key over the
calendar day in UTC, `BACKLOT_HUBSPOT_PER_DAY` a day (250000, a free portal's), with search and
`/crm/v4/associations/` sharing a day of their own. Outside those two it also carries `-max` 100,
`-interval-milliseconds` 10000, `-secondly` 10, and `-remaining` and `-secondly-remaining`, counted
over the 10 seconds up to the answer. A 401, a 405, a 406 and the 404 for a path no route serves
carry none and count against neither. Nothing is refused past either count.

### Jira — `/atlassian/rest/api/3` (and `/2`)

| Endpoint | Notes |
|---|---|
| `search/jql` | `GET` or `POST`. Without `fields`, each issue is its `id` alone. JQL `project` `=`\|`!=`\|`in`\|`not in`, `text`\|`summary`\|`description` `~`\|`!~`, `created`\|`updated`\|`resolved`\|`resolutiondate`\|`duedate`\|`due` `=`\|`!=`\|`<`\|`<=`\|`>`\|`>=`\|`in`\|`not in`\|`is`\|`is not` a date, `EMPTY`, `now()` or `startOf`\|`endOf` `Day()`\|`Week()`\|`Month()`\|`Year()`; clauses are joined by `AND` and `OR`, negated by `NOT` and grouped by parentheses |
| `issue/{key}` | `fields` |
| `issue/{key}/comment` | `startAt`, `maxResults` (max 100), `orderBy` `created`/`+created`/`-created` |
| `field` | |
| `issueLinkType[/{id}]` | Lists none, and finds none by id, for a caller with no credential that resolves |
| `project/search` | `expand` `description`\|`issueTypes`\|`projectKeys`\|`permissions`\|`insight`; `lead` is not served |
| `project/{key}/role[/{id}]` | `{key}` is the key or the id `project/search` lists. Admin token only: any other caller who sees the project gets 401 `You cannot edit the configuration of this project.` |
| `serverInfo` | |

`search/jql`, `issue/{key}`, `issue/{key}/comment`, `field`, `issueLinkType[/{id}]` and
`serverInfo` are served under `rest/api/2` as well as `/3`. Under `/2` an issue's `description` and a
comment's `body` are text rather than ADF, and every link is under `/2`.

Issue and comment reads accept the key or the exact numeric `id` reported by search and issue
responses. Numeric ids are assigned uniquely at import, including when keys hash alike, and remain
stable across appended shards. Databases built before `jira_issues.numeric_id` was added must be
re-imported; the startup schema check names the missing column.

A JSON body is `application/json;charset=UTF-8` — no space after the semicolon, `UTF-8` upper-case —
as real's is on every route and status measured, except where real answers a different type
altogether: the RFC 7807 refusals (a type-conversion 400, the 405, the 415) are
`application/problem+json;charset=UTF-8`, the gateway's 403 for a bearer it cannot read as a Connect
token is the bare `application/json`, or XML for an `Accept` that names `application/xml` and
nowhere names `application/json`, matched as text in any case, and the 400 for a `;` in a path is
the bare `application/json` too where it is JSON. An `Accept` admitting no JSON draws a 406 in that
RFC 7807 shape, behind a 405 and a 415 and ahead of the 401, a bad parameter's 400 and whatever the
route answers, on every operation but the ones `backlot/data/jira_unserved.json` marks, and one with
any member Jira cannot read draws it with no body; the 401 takes its media type from `Accept`. A `q`
named in another case (`Q=2`) that is no quality fails an answer as it is written: a route's answer,
the 401 and the `orderBy` refusal are Jira's 500 page, its other refusals as they were.

A trailing slash is not part of a path on either product, and a run of slashes inside one is a
single slash — both spellings answer what the canonical one answers, though a refusal echoes the
path with its trailing slash kept. A `HEAD` is the `GET` with the body left off and declares no
length but on Jira's 401 to an unauthenticated caller, which is where Jira parts from Confluence. An
`OPTIONS` is 200 for a caller whose credential resolves, with an empty `text/html` body, an empty
`Accept-Patch`, an `Allow` naming the methods the vendor serves at that route — the `PUT` and
`DELETE` on an issue among them, which Backlot does not serve — and a quota of its own; anyone else
gets Jira's 401.

A `PATCH` never reaches either product: the gateway answers 400 on Jira and 405 on Confluence. Nor
does a method the CDN refuses itself: `TRACE` and `CONNECT` are its 405, and any other method it
does not pass on is its 403 or 400 by how the method is spelled. Its firewall turns back a path that
carries a script tag or a directory step with a 403, and the CDN one with a `%00` byte or a `%` that
two hex digits do not follow with a 400, each its own page. Behind those, and ahead of the gateway's
`PATCH`, a `;` anywhere in a path, bare or escaped, once (`%3B`) or more (`%253B`), is a 400 with
`Access-Control-Allow-Origin: *`: `{"message":"","status":400}` where `Accept` holds
`application/json` as written, a page otherwise. An encoded slash or backslash under `/wiki/` (but
`/wiki/spaces/`) is Confluence's own 400, and an encoded backslash on Jira the same page outside
the nineteen top-level prefixes that keep it (such as `/browse/` and `/jira/`), where Jira takes
an encoded slash apart and routes what it decodes to.

A path no route serves is RFC 7807 at 404 with `No endpoint <METHOD> <path>.` where Jira publishes
nothing at it, but a `[` or `]` in the path, escaped or bare, makes that 404 and a type-conversion
400 pages of Jira's web app; at an operation it publishes and no route here serves — reached by a
path with no route or by a method a served route does not take — a `Content-Type` the operation does
not take is its 415 for any caller the gateway lets through, and after that a caller with no
credential gets Jira's 401 where the operation will not run anonymously
(`backlot/data/jira_unserved.json`); otherwise it is the operation's own answer, an issue's or a
project's 404 for a key that names nothing, and the no-route 404, or on a served route's path its
405, is the gap the baseline acknowledges. That is under `/atlassian/rest` only: outside the two API
mounts the site is its web app, `/browse` at 200, the root a redirect to log in or to
`/jira/for-you`, and Jira's own not-found page for the rest.

Every answer past the CDN carries `atl-request-id`, `atl-traceid`, `x-content-type-options` and
`x-xss-protection` (the 400 for a bare `;` neither id), and Jira's own answers add `x-arequestid`,
`cache-control` and `timing-allow-origin`, which the gateway's refusals (the Connect-token 403, a
`PATCH`) do not carry; a caller whose credential resolves also gets its own `x-aaccountid`, and the
burst quota's four (`ratelimit`, `ratelimit-policy`, `x-ratelimit-limit`, `x-ratelimit-remaining`)
where a route answers or an `OPTIONS` asks at one, counted per method and route. An anonymous
request carries none of those five, and the no-endpoint 404, a 405, a 406 and an unserved
operation's 415 carry the account id alone.

### Linear — `/linear/graphql`

**GraphQL only**, one endpoint: a `POST` with a JSON body, or a `GET` with the query in its query
string. Apollo Server serves a `GET` with no `Content-Type`, or a form or `text/plain` one, only
beside an `apollo-require-preflight` or `x-apollo-operation-name` header, its check that a
browser preflighted the request. Express hands Apollo Server `/graphql` in any case, alone or with
a slash and anything after it, once Linear's front has turned a backslash into a slash, decoded an
escape of a letter, a digit or one of `-._~`, resolved the dot segments and then folded a run of
slashes into one, so each of those paths is the endpoint too, but for one where a `..` with a
segment after it climbs past the root, which Cloudflare refuses with its 400; `/` answers a `GET` or
`HEAD` with a greeting and an `OPTIONS` with the methods it takes, and any other method there, or
any other path, Express's 404 page.

Every answer past the load balancer carries `x-request-id` and, to a request with an `Origin`,
`Access-Control-Allow-Origin` and `Access-Control-Expose-Headers`. Express's answers add
`Cache-Control: private, no-cache, no-store, must-revalidate` where they carry none of their own,
and `Vary`, and all but its 404 page, `OPTIONS /` and a `HEAD`'s 200 an `ETag`; a `GET` or `HEAD`
whose `If-None-Match` names that `ETag`, or is `*`, draws Express's 304, without `Accept-Encoding`
in `Vary`. Apollo Server's JSON ends in a newline. An answer to a document Linear ran, or whose
variables it refused, carries `x-ratelimit-requests-limit` (2,500 an hour under an API key, 1,200
with no credential), `x-ratelimit-requests-remaining` and `x-ratelimit-requests-reset`, an hour past
the answer. One to a document Linear ran also carries `x-complexity`, what the document cost, and
`x-ratelimit-complexity-limit` (3,000,000 points an hour under an API key, 100,000 with no
credential), `x-ratelimit-complexity-remaining` and `x-ratelimit-complexity-reset`. Linear's
rate-limiting page does not give the cost Linear charges, which is the one served here
(`backlot.graphql.linear_complexity`). A document of more than 10,000 points is refused before it
runs with Linear's 400 `Query too complex`, which carries none of these headers. A spent budget is
not refused.

Root `Query` fields:

| Query field | Notes |
|---|---|
| `issues` | |
| `issue(id:)` | UUID *or* `ENG-123` |
| `issueVcsBranchSearch(branchName:)` | the first issue the name holds the identifier of, or null |
| `team(id:)` | UUID, key, or name |
| `teams` | |
| `comments` | |
| `users` | |
| `searchIssues(term:)` | identifier, a word of the title or description, or of a comment |
| `documents` | always empty: a corpus carries no Linear documents |
| `teamMemberships` | |
| `viewer` | |

Plus the `Team.{issues,members,memberships,states,labels,projects,cycles}`,
`User.{assignedIssues,createdIssues,teamMemberships,teams}` and `Issue.{comments,labels,children,relations,inverseRelations,attachments,releases}`
connections, `Team.membership(userId:)`, and the by-id roots (`user`, `workflowState`, `project`, `issueLabel`, `cycle`,
`release`, `attachment`, `issueRelation`, `teamMembership`) the official SDK's lazy relation accessors
call.

Relay pagination (`first`/`after`, `last`/`before` → `{nodes, pageInfo}`), server-side `filter`
compiled into SQL, and full introspection.

`contains`, `startsWith` and `endsWith` are case-sensitive; `containsIgnoreCase` and
`eqIgnoreCase` are not (see `_Comparator.render` in `backlot.graphql.linear_filters`).

### Microsoft Teams — `/msgraph/v1.0`

Microsoft Graph's own base path, so a Graph client changes its base URL and nothing else.
Responses are OData: `@odata.context`, `value`, and an absolute `@odata.nextLink` carrying a
`$skiptoken` (`$skipToken` on an expanded thread's continuation). Errors are real status codes with
an `{"error": {"code", "message"}}` body.
Shapes, status codes and query-option answers below were measured against graph.microsoft.com in
October 2026, with app-only and delegated tokens, on a tenant with a private channel.

| Endpoint | Notes |
|---|---|
| `me` | `$select` |
| `me/joinedTeams` | The one team this corpus models. `$select`, keeping a name the type does not declare |
| `users` | `$top` (1–999, default 100), `$skiptoken`, `$select`, `$filter`, `$search`, `$orderby`; `@odata.count` only with `$count=true` and `ConsistencyLevel: eventual` |
| `users/$count` | The number of users `$filter` and `$search` keep, as `text/plain`; only with `ConsistencyLevel: eventual`. `$top`, `$select`, `$count` and `$orderby` are ignored, and `$skip` refused |
| `users/{id}` | Object id *or* userPrincipalName |
| `users/{id}/joinedTeams` | The same answer as `me/joinedTeams`: a scoped token's own, and another person's a `403`; the admin token, anyone's |
| `teams/{team-id}` | The team, with the settings a new team has. `$select`, keeping a name the type does not declare |
| `teams/{team-id}/channels` | Every visible channel in one response: no paging. `$select`, `$filter` |
| `teams/{team-id}/channels/{channel-id}` | `$select`; the method that reports `layoutType` and `summary` |
| `teams/{team-id}/channels/{channel-id}/messages` | Root messages, newest reply chain first. `$top` (1–50, default 20), `$skip`, `$select`, `$expand=replies` |
| `.../messages/{message-id}` | A root; a reply's id is a `404` here, and an id that names nothing a `403` |
| `.../messages/{message-id}/replies` | Newest first, paged as messages are; `$skip` drops that many from the `$top` page |
| `.../messages/{message-id}/replies/{reply-id}` | One reply; one of another root is a `404`, and an id that names nothing a `403` |
| `teams/{team-id}/channels/{channel-id}/members` | `aadUserConversationMember` objects, all of them: `$top` is ignored. `$select`, `$filter` |

On the Teams collections `@odata.count` is the number of items on the page; on `/users` it is the
total, sent only for an advanced query. A credential that does not resolve is the 401 before
anything else, on any path and any method, as it is live. Every answer carries `request-id` and
`client-request-id` headers — the ids its `innerError` names, the second echoing a GUID the caller
sent — and a 200 is served as `application/json;odata.metadata=minimal;…` under `OData-Version:
4.0`.

Query option names match in any case; the Teams routes read them with or without the `$`, the
directory's (`/me`, `/users`) refuse one without it, and every route refuses one given twice. A
`$select` without the `$` projects the same but leaves the list out of `@odata.context`. Property
names and enum members in `$select`, `$filter` and `$orderby` match in any ASCII case and are
answered in the declared spelling, and an `$expand` must name a navigation property. `$top` and
`$skip` are 64-bit integers: ASCII digits with an optional sign and .NET's blanks around them
(U+001C–U+001F are not among them); past Int64 a value is refused as not one, echoed cut to 1,024
characters, and past Int32 each option has the validator's limit. An empty `$skiptoken` is refused
on the Teams routes before anything else, and a blank one is the first page.

A Teams route reads its query in Graph's order: the values of `$top` and `$skip`, then the property
names a `$filter`, `$orderby`, `$select` or `$expand` uses, then the options the method allows none
of and the validator's limits, then its own checks, and only then the team, channel or message, so a
refused query is a `400` whatever it names. The options each method refuses: every Teams method
`$format`; the channel listing `$skip`, `$search`, `$orderby`, `$expand` and `$count`, and then
`$top` and `$skiptoken` in words of its own; get-channel every option but `$select`; get-team every
option but `$select` and `$expand`, and then every `$expand` that binds; the message listing
`$orderby`, `$count` and `$search`, and a `$filter` that binds in words of its own; replies
`$orderby`, `$filter`, `$count` and `$search`; a single message or reply `$top`, `$skip`,
`$skiptoken`, `$orderby`, `$filter` and `$count`, and `expand=replies`; members `$skip`, `$orderby`,
`$count` and `$search`, with a `$skiptoken` a `502`; `joinedTeams` every option but `$select` and
`$filter`, which it ignores. On `/me` and `/users/{id}`, `$filter`, `$search` and `$skiptoken` are
refused and `$top`, `$orderby` and `$count` ignored; `/users` refuses `$skip`. A `$skiptoken` that
does not decode is a `400`, and a `502` on replies, as live.

`$filter` is read as Microsoft's OData library reads it (`backlot/odata.py`): `eq`, `ne`,
`gt`/`ge`/`lt`/`le`, `has`, `in`, `add`/`sub`/`mul`/`div`/`mod`, `and`, `or`, `not` and `any`/`all`
over a collection (`roles/any(r:r eq 'owner')`), with operators in any case and `not` binding
tighter than a comparison; string, number, date, date-time and enum literals, and `true`, `false`
and `null` in lower case only; the string functions `startswith`, `endswith`, `contains`, `indexof`,
`concat`, `tolower`, `toupper`, `trim`, `length` and `substring`; and a boolean property as a
predicate on its own. A number is typed as the library types it — an integer the narrowest integer
type that holds it, a fraction the first of `Edm.Single`, `Edm.Double` and `Edm.Decimal` that holds
it exactly — and computed as .NET computes that type: an integer division truncates, a `Single` is
rounded as one, and a floating division by zero is an infinity or NaN. Each property is typed as
Graph's CSDL types it, so a comparison of mismatched types, a collection where one value belongs, a
function given the wrong arguments and a filter that is not a boolean are each refused in the
library's words, and an empty filter is none. Parsing gives up past 800 levels of the library's
recursion (99 parentheses fit), and the validator refuses a lambda inside a lambda and, on the
channel and member listings, a filter of more than 100 nodes. A boolean ordered against another, and
an integer or decimal divided by zero, bind and are refused once the team or channel is found, as
.NET cannot run them; the division is Graph's `500`. Channels and members compare strings with
regard to case, and every route orders them as .NET's culture comparison does.

The directory reads a filter in its own terms after the library binds it, without regard to case,
and refuses in the order the filter is written: first a comparison that is not a property against a
constant (a function or arithmetic on its left is `Invalid expression caused by operator '…'`, two
properties, two constants or a bare property `Unsupported Query.`), then a property it does not
have, `gt` and `lt`, `contains`, `ne` without `$count=true` beside it, and, outside an advanced
query (`ConsistencyLevel: eventual`), a comparison with null, `endswith`, `not` and a lambda; within
one comparison, a plain query reads the property before the operator and an advanced one after. A
constant before a property is read as the property before it, the operator unchanged. `$search`
takes `"property:term"` clauses, matching words that start with the term, joined by `AND`, `OR` or a
blank, and needs the header too. Outside an advanced query a filter joins at most 15 children with
`or`, an `in` list's values among them, and 25 with `and`. `$orderby` takes `displayName` and
`userPrincipalName`, refuses a constant, and is refused beside a `$filter` outside an advanced
query. The directory reads `$count` (`true` or `false`, exactly) first, then `$top`, then
`ConsistencyLevel` — which it refuses twice or naming anything but `eventual` — then `$search` and
`$orderby` as written, then the filter, and answers a `$format` other than JSON with a `415`.

A path is read as Graph reads it: the version and resource names in any case, an id as an OData key
segment (`teams('{id}')`), a GUID in either case, and trailing slashes. An id that is not one is a
`400` (`teamId needs to be a valid GUID.`, `channelId is not valid.`, and a message or root id that
is not an unsigned 64-bit number), another version a `404`, and `OPTIONS` or `HEAD` an empty `405`
before the credential is read. A write is not served: one with no `Content-Type` is a `400`, and a
`POST` to `/me` a `405`.

A private channel the caller is not in is left out of the listing, and every method that names it
by id answers `403 Forbidden` — the status Graph gives, which does tell the caller the id exists.
A channel id the team does not have is a `404` from get-channel and members and a `410 Gone` from
the message methods; another team's id is a `404` worded per method.

A standard channel's members are the whole team — everyone in the directory — and a private
channel's are the people granted it. One team, and channels only: a Backlot corpus has one org and
no DMs, so `chatId` is null on every message. A message `id` is its creation time in epoch
milliseconds and its `etag` the last-modified time in the same units, which an edit or a reaction
moves; a reply does not move its root's, but it does move the root up the listing. A system event
is served as `messageType: unknownFutureValue` unless the request sends
`Prefer: include-unknown-enum-members`.

**Not modelled:** the order of an advanced directory query's results (live, an index order of its
own; here, userPrincipalName order), a directory filter over a property the default answer leaves
out (`accountEnabled`, `createdDateTime`; here null, as a corpus states neither), owners (every
member's `roles` is empty, and `summary.ownersCount` 0), deleted messages (live keeps them in the
listing with `deletedDateTime` set), a system event's typed `eventDetail`, the `post` channel
layout, the `19:<base64url>@thread.tacv2` id a private or General channel has live (every channel id
here takes the 32-hex form), paging of a standard channel's members (live pages them in pages
shorter than `$top`; here all of the directory is one page), which unknown message ids live answers
`403`, `404` or `400` (it depends on the number's range; here every unknown id is a `403`), the beta
version and the service document at `/v1.0`, the request URI length past which the front end answers
`414` to a request line that ends (one that has not ended by its 40,960th byte is answered as real
answers it), chats, writes, and real tenant authorization. Imported reply times must advance by a
whole second, and at most 1,000 ids fit one channel-second, both because an id is a creation
millisecond; an edit must not precede its message.

### Notion — `/notion/v1`

Every route requires a `Notion-Version` header and answers `missing_version` without one — or
with a version Notion does not publish — as the real API does; the value picks the database model,
which is what the notes below name.

A URL Notion does not publish is `invalid_request_url` at 400, which the real API answers before it
reads the credential or the version. The method is part of that URL: a `GET` on a route that
answers `POST` is the same 400 rather than a 405, with `TRACE` the exception real refuses at the
front door with Cloudflare's own 405 page. An operation Notion publishes and Backlot does not serve
(`PATCH pages/{id}`, `POST comments` and the other `missing` operations in
`backlot/fidelity/baseline/notion.json`) answers the credential's 401 as a served route does, and
a request that clears the credential and the version gets the 400, as there is no operation to run.
The three OAuth client endpoints among them, `POST oauth/token`, `oauth/introspect` and
`oauth/revoke`, answer `{"error":"invalid_client"}` at 401 instead, whatever the credential, as
Backlot registers no OAuth client. One trailing slash is not part of a URL (`users/me/` is served
as `users/me`, where a second slash is a segment and gets the 400), and a `HEAD` is the `GET` with
the body left off. A path in another case, `USERS/ME` for one, is the 400 here, where real gives a
missing or unresolved credential the lower-case path's 401 and only a token that resolves the 400,
and `PROPFIND` or `QUERY` is the framework's 405 here, where real answers the URL's 400. A
credential that is not `Bearer <token>` (no header, no scheme, `Basic`, GitHub's legacy
`token <t>`, or a bearer with a second word after its token) is refused by naming the format, where
a bearer whose token does not resolve is `API token is invalid.`, with `additional_data`
`{"reason":"token_invalid"}` ahead of the `request_id`. Each refusal named here but the
framework's 405 carries a `request_id` in the body and `x-notion-request-id` on the response, one
value; real's differs per response and this one is derived from the request, so a corpus served
twice answers the same id. Past the front door, an answer to a `GET`, `HEAD`, `POST`, `PATCH`,
`PUT`, `DELETE` or `OPTIONS` carries the eight headers real's application sets
(`x-frame-options: SAMEORIGIN`, `content-security-policy: default-src 'none'` and the rest of
`backlot.routers.notion.APPLICATION_HEADERS`), and the body reader's refusals below carry none, as
on real. Each JSON answer to those methods carries Express's weak `ETag` over its body, the body
reader's refusals included, and a `GET` or `HEAD` sent `If-None-Match: *` whose answer would be a
2xx gets a 304 instead, as real answers one; the tag of a repeated request repeats here, where
real's `request_id` makes each of its tags new.

A request is read as the real API reads it before anything is looked up. A JSON body is read first,
ahead of the credential and the version, as Express reads one: a body that does not parse is
`invalid_json`, a charset or a `Content-Encoding` it cannot read is its 415 and a body past 512000
bytes its 413, and a body sent as anything but `application/json` is not read at all. The query
string is parsed as Node's `qs` parses one, so a repeated key is `Conflicting values` and a
bracketed one an object, each value is read as Notion's validator reads it (`01` is 1, `0x10` is 16,
`TRUE` is `true`), and a member a route does not take is refused by name, on a `GET`'s body as on
its query string; `pages/{id}` and `comments` serve an unknown query parameter, as on real. A
refusal quotes a value back as JSON cut after 55 UTF-16 units. A list starts at the item a
`start_cursor` names and hands back the next item's id as its cursor (a data source query's is
`s:<session>:<row>`), and a `page_size` of 0, past 100 or below 0 is the whole page, the empty page
or a refusal, route by route as real answers it.

| Endpoint | Notes |
|---|---|
| `POST search` | `filter` narrows to an object type and to the trash, which is empty here; `sort` is refused where real refuses it and otherwise not applied |
| `pages/{id}` | `filter_properties` selects a data-source row's properties by id or name, in the order listed; a lone `filter_properties=` selects none, any other empty name or an unknown one is refused, and a workspace page keeps its title |
| `blocks/{id}` | |
| `blocks/{id}/children` | A heading is never toggleable (`is_toggleable: false`) and a paragraph has no icon (`icon: null`) |
| `databases/{id}` | Version-aware: `data_sources` from `2025-09-03`, inline `properties` before it |
| `POST databases/{id}/query` | Versions before `2025-09-03` only |
| `data_sources/{id}` | `2025-09-03` and later only |
| `POST data_sources/{id}/query` | `2025-09-03` and later only. `filter` and `sorts` are refused where real refuses them, a property the data source does not have included, and are not applied; `filter_properties` narrows each row |
| `users[/{id}]` | |
| `users/me` | |
| `comments` | |

### Amazon S3 — `/s3`

Addressed as S3 operations rather than paths, which is how the AWS SDKs and CLI reach them. Point a
client at `/s3` with **path addressing** — the bucket belongs in the path, not the host, so a
virtual-hosted client looks for `acme-artifacts.localhost:8000` and finds nothing.

| Operation | Notes |
|---|---|
| `ListBuckets` | `max-buckets`, `prefix`, `continuation-token` and `bucket-region`, paged and refused as real pages and refuses them, with each bucket's region beside its ARN once one is sent. An unsigned request is real's 307 to the product page |
| `HeadBucket` | The listing's parameters are refused as the listing refuses them, apart from the `max-keys` range, as on real |
| `GetBucketLocation` | |
| `GetBucketVersioning`, `GetBucketAcl` and the rest of a bucket's configurations | Each as real answers a bucket nobody configured, byte for byte: the default where real has one (`?acl` the owner's `FULL_CONTROL`, `?encryption` SSE-S3, `?default-storage-class` `STANDARD`, `?versioning` and `?accelerate` empty) and real's 404 where it has none (`NoSuchCORSConfiguration`, `NoSuchBucketPolicy`, `NoSuchTagSet` and the rest). The four configuration lists are empty and read `id` and `continuation-token` as real does |
| `ListObjectVersions` | Every key as its one version, `null` and the latest, since no bucket here is versioned. `prefix`, `delimiter`, `key-marker`, `version-id-marker`, `max-keys`, `encoding-type`, paged and refused as real pages and refuses them |
| `ListMultipartUploads` | Always the empty page, since data enters through `backlot import` and no upload is ever in progress. `prefix`, `delimiter` and `key-marker` are echoed, `max-uploads` and `encoding-type` validated and echoed, as real does |
| `ListObjects` | The bare bucket GET, and what any `list-type` other than `2` selects. `prefix`, `delimiter`, `marker`, `max-keys`, `encoding-type`; `Marker` echoed, `NextMarker` under a delimiter, an `Owner` on every object |
| `ListObjectsV2` | Selected by `list-type=2`. `prefix`, `delimiter`, `start-after`, `continuation-token`, `max-keys`, `encoding-type`, `fetch-owner`; `KeyCount` and the continuation tokens, an `Owner` on every object only under `fetch-owner=true` |
| `GetObject` | `Range`; `partNumber`, where part `1` is the whole object as the 206 of its range, a higher part real's 416 and a number outside 1 to 10000 or one beside a `Range` real's 400; `versionId=null`, the one version each key has, where any other `versionId` is real's 400; checksum mode, where an answer holding the whole object carries its CRC-64/NVME and another mode is real's 400; and `If-Match`, `If-Unmodified-Since`, `If-None-Match` and `If-Modified-Since`, read as real reads them and answered with its 304 or 412 ahead of the range and the part. A key in a bucket that does not exist, or that the caller cannot see, is `NoSuchBucket`, as on real |
| `HeadObject` | |
| `GetObjectAcl`, `GetObjectTagging`, `GetObjectAttributes` and the rest of an object's sub-resources | Each as real answers an object with no tags or annotations, written with no checksum header, in a bucket without Object Lock, byte for byte: `?acl` the owner's `FULL_CONTROL`, `?tagging` an empty `TagSet`, `?attributes` the ETag, checksum, storage class and size asked for, `?annotation` no annotations and `NoSuchAnnotation` for one named, `?legal-hold` and `?retention` real's 400 for a bucket without Object Lock, and `?torrent` real's 405 |
| `ListParts` | Always `NoSuchUpload`, since no upload is ever in progress; `max-parts` and `part-number-marker` validated first, as real does |
| `GetPart` | A GET of `?part` with an empty value, beside no sub-resource but `uploadId`. Always `NoSuchUpload`, since no upload is ever in progress, once real's 400s pass: a missing `uploadId` or `partNumber`, a part number outside 1 to 10000, a `response-*` override, a `versionId` and a checksum mode real does not take. Beside another sub-resource, and on a HEAD, `?part` is ignored, as on real |

An object's GET and HEAD also read the six `response-*` query parameters, `response-content-type`,
`response-content-language`, `response-expires`, `response-cache-control`,
`response-content-disposition` and `response-content-encoding`: each sets the header it names on the
200 and the 206, every one but `Content-Type` on a 304, and leaves the bytes as stored. Their names
are case-sensitive, a repeated one is read from its first value, and a control character other than
a tab comes back as a space. A value real cannot put in a header, a non-Latin-1 character or an
unclosed quote, is its 400 `InvalidArgument`, at a bucket's path too, where an override sets
nothing, and so is a name that starts with `response-` and is not one of the six; an override on an
object's GET or HEAD sent unsigned is its 400 `InvalidRequest`, unless a sub-resource or a
`versionId` other than `null` is beside it.

The other sub-resources are answered as real answers them. `?session` is the listing: CreateSession
is for directory buckets only and real S3 answers it with the listing on a general purpose bucket. A
sub-resource whose operations are all on another method, `?delete` and a key's `?restore` and
`?select` among them, is the 405 a GET or a HEAD naming it gets, and a key's `?uploads` on a GET is
real's 400. A `?partNumber` at a bucket's path, which names a part of an object, is real's 400 on a
GET, a HEAD, a `PUT`, a `POST`, a `DELETE`, a `PATCH` and an `OPTIONS`. Beside `?uploadId` an
`OPTIONS` reaches the CORS preflight, while a GET, a HEAD, a `POST`, a `DELETE` and a `PATCH` get
UploadPart's 405. At a bucket's path `?torrent` is real's 405 and `?uploadId` real's 400 once the
bucket is found. At a key's path `?accelerate`, `?cors`, `?inventory`, `?lifecycle`, `?location`,
`?notification`, `?policy`, `?replication`, `?requestPayment`, `?versioning` and `?website` are the
bucket's answer whatever the key, and `?logging` and `?versions` real's 400s; a bucket's other
sub-resources are ignored there, as on real. A `versionId` at a bucket's path is real's 400 on a GET
and on the writes that refuse it there, and at a key's beside a selector whose operation takes none,
a `?website` with a value real's 400 at either path, and an `annotationName` at a key without the
`annotation` it belongs to real's 400, which most of real's front ends answer a GET with and a few
answer as if it were absent. An `annotation` with a value, `?annotation=x`, is GetObject, as on
real, and the rest of the query is read without it, an `annotationName` beside it ignored; a `part`
with a value, `?part=x`, is GetObject too. Two sub-resources at once are `InvalidArgument`, as on
real S3, and an unknown query key is ignored, as on real S3.

A method no operation above serves answers what real answers: the 405 that names the method and
whether the resource is a `BUCKET`, an `OBJECT` or the `SERVICE`, the 400 an `OPTIONS` without an
`Origin` gets from real's CORS front end and the 403 it gets with one, and the 412 a bucket `POST`
gets. A sub-resource selector decides for itself, as on real: `PATCH ?acl` is the 405 naming `ACL`,
and two selectors are the conflict a GET gets. The methods real answers by writing — a `PUT` or
`DELETE` on a key, a `DELETE` on a bucket, a bare bucket `PUT` (CreateBucket), and a selector's own
write method such as `POST ?delete`, `PUT ?acl` or a key's `POST ?uploads` — are `NotImplemented`
(501), since the corpus is served as it was imported. Every one of them but CreateBucket first
resolves the bucket it names, and one that does not exist, or that the caller cannot see, is
`NoSuchBucket` instead, as on real. Four are then checked as real checks them before it writes: a
bucket's `POST ?restore`, which names no object, is real's 400; `POST ?delete`, at a bucket's path
or a key's, is refused for its checksum headers, its `Content-MD5`, a body real's schema does not
take, an empty key and a digest the body does not match; a key's `PUT ?encryption` for a Signature
Version 2 signature, its `Content-MD5`, its body, the key and the KMS key's ARN; and a key's `PUT`
(PutObject) for its `Content-MD5`, its checksum headers, an aws-chunked payload hash with no decoded
length (real's 411) and a digest the body does not match. A `PUT` or a `POST` whose signed
`x-amz-content-sha256` is a digest the body does not have is refused with real's
`XAmzContentSHA256Mismatch`, which real named on PutObject, `PUT ?tagging`, `PUT ?versioning`,
`POST ?delete` and `PUT ?encryption`, and one naming a trailer on any operation but PutObject with
the 400 real answered a read, a `DELETE`, `POST ?delete` and `PUT ?tagging` with. The `Allow` on a
405 names what Backlot serves rather than real's own methods. A method S3 defines nothing for at
all, `TRACE` among them, is the 400 real answers it with rather than a 405.

A signed call is SigV4, SigV4a or Signature Version 2, in the header or the query, each of which
real verifies; see [auth.md](auth.md). The region a SigV4 credential scope names has to be
`us-east-1`, the one this server presents, and another is real's `AuthorizationHeaderMalformed` in
the header and `AuthorizationQueryParametersError` in the query, naming both regions; a SigV4a
region set has to name it too, and one that does not is real's `RegionSetMismatch`. A SigV4 or
SigV4a header has to carry an `x-amz-content-sha256` real takes, and a header real requires to be
signed, `Host`, `Content-MD5` or an `x-amz-*` one but `x-amz-content-sha256`, that is sent unsigned
is real's `AccessDenied` naming it (`HeadersNotSigned`). An unsigned one is an anonymous caller's,
as on real, and an anonymous caller can see no bucket, so it is `NoSuchBucket` wherever a signed
caller that cannot see the bucket would be; real says `AccessDenied` for a bucket that exists, which
would tell an unsigned caller which names the corpus holds. The method refusals above answer an
unsigned request as a signed one, as on real, and so do the 405 a GET or a HEAD gets for a
sub-resource, the conflict of two and the parameter refusals before the bucket. A signature that is
sent and does not verify is refused ahead of each 405, with real's members naming the string this
server signed and, for SigV4 and SigV4a, the canonical request it signed it over, and after the
conflict and the parameter refusals, as on real. Each other credential refusal is real's own code
and message too. The two annotation reads, a GET of `?annotation` at a key without or with an
`annotationName` (ListObjectAnnotations, GetObjectAnnotation) and a HEAD of either, are the
exception to the unsigned answer and to Signature Version 2: they take SigV4 or SigV4a alone, and
one sent unsigned or with Signature Version 2 is real's 400 `InvalidRequest` asking for Signature
Version 4, after the conflict of two, the parameter refusals before the bucket and a V2 credential's
own shape, and ahead of the bucket, of the 405 a signed HEAD gets and of a V2 key or signature.
The same credential check applies to `PUT`, `POST`, `DELETE` and `PATCH` of `?annotation` at a
key, with or without `annotationName`, after a selector conflict and before body or checksum
checks. These methods read the first `annotation` value as a GET does: a nonempty value selects
the ordinary object operation. They do not parse the listing's `max-annotation-results`. Signed
with SigV4 and with an `annotationName`, the path names one annotation: `POST` and `PATCH` are
real's 405 for `OBJECT_ANNOTATION` with `Allow: DELETE, GET, PUT`, and `PUT` and `DELETE` are
`NoSuchBucket` for a bucket that does not exist, then real's 400
`UserAnnotationNameMustBeSpecified` for an empty name, then the 501 every write gets. GetPart
does not take Signature Version 2 either: a V2 credential that verifies is real's 400
`InvalidRequest` asking for `AWS4-HMAC-SHA256` once the bucket is found, ahead of GetPart's own
400s, and so is one whose key or signature real does not take, whatever the bucket, where real
looks the bucket up first for those too; one refused for its shape is that refusal.

### Slack — `/slack/api`

Each method answers on `GET` and `POST` alike, as the real Web API does, and `PUT`, `PATCH` and
`DELETE` run it as a `POST` does. A `HEAD` is the `GET` with its body left off, an `OPTIONS` is
`{"ok":true}` on any method name, whatever the credential, and a `TRACE` is CloudFront's 405 page.

| Method | Notes |
|---|---|
| `conversations.list` | `types` left out defaults to `public_channel` as the real API does, and a `types` of commas and ASCII white space alone lists no channels — pass `public_channel,private_channel` to crawl both. This corpus has no DMs, so `im`/`mpim` select nothing, and an unknown value is `invalid_types` |
| `conversations.info` | |
| `conversations.history` | `oldest`, `latest`, `inclusive`; a `limit` from 1001 to 9223372036854775807 serves the default page and adds `"warnings": ["max_count_limit"]` |
| `conversations.replies` | `oldest`, `latest`, `inclusive`, paginated |
| `conversations.members` | Per-channel, paginated |
| `users.list` | |
| `users.info` | |
| `search.messages` | a `count` past 100 serves 20 and adds `max_count_limit` to `paging` and `pagination`, and a negative `count` serves 1 |
| `search.all` | the same `count` rule on `messages` and `files` |
| `search.files` | the same `count` rule |
| `auth.test` | |
| `api.test` | Auth-free connectivity check; a token it is sent meets the checks of the other methods' tokens, and `args` echoes it as `token` |
| `chat.postMessage` | `thread_ts` posts a reply in that thread |
| `chat.postEphemeral` | Stores nothing, as an ephemeral message is in no channel's history |
| `chat.update` | The author's own message |
| `chat.delete` | The author's own message, a corpus one included |
| `chat.getPermalink` | |
| `reactions.add` | |
| `reactions.remove` | The caller's own |
| `reactions.get` | |
| `reactions.list` | The caller's own, from writes rather than the corpus |

Of the nine below the reads, six write and three read what they wrote (`chat.getPermalink`,
`reactions.get`, `reactions.list`). A write lands in a per-server overlay and the corpus file is
never written; [Writes, and where they go](write-overlay.md) covers what a read then sees, how to read
the overlay back and how to reset it. `chat.postMessage`, `chat.postEphemeral`, `chat.update`,
`chat.delete`, `reactions.add` and `reactions.remove` accept a JSON body as well as a form, which
is what their `consumes` declares and where `slack_sdk` puts three of them.

`users.info` resolves the built-in `USLACKBOT`, and `users.list` includes it first, before the
corpus roster. It counts toward page limits and cursors. Its timezone fields retain the measured
Pacific Standard Time snapshot rather than following daylight saving time; its avatar revision is
synthesized, and its images use Slack's public Slackbot assets. It has no email or `has_2fa`.

A person the [roster](../backlot/schemas/README.md) marks `deactivated: true` is Slack's offboarded
member: `users.list` and `users.info` answer them `deleted: true`, `conversations.members` and
`num_members` drop them from every channel while their messages stay in channel history, and their
own token is answered `account_inactive`. Slack alone draws it — the same token still reads every
other source, because the state is Slack's rather than an org-wide suspension.

A channel the caller cannot see is refused by id as well as hidden from the listing:
`conversations.info`, `.members`, `.history` and `.replies` all answer `channel_not_found`, the same
answer an id that names nothing gets, so a private room's name, purpose and membership are not
readable from its id alone. A required argument that was never sent is `invalid_arguments` rather
than a `not_found` for something the caller never named.

A POST's body is read before the method runs, ahead of its credential and its arguments, as the real
Web API reads it. A body with no Content-Type is `missing_post_type`, one under a media type other
than `application/json`, `text/plain`, `application/x-www-form-urlencoded` and
`multipart/form-data`, spelt so, is `invalid_post_type` unless it carries an argument read as a form
(a Content-Type starting with the form type in any case is read as one) or as multipart (a media
type that is a prefix of `multipart/form-data` in any case, with a boundary:
`multipart/form; boundary=b` and `; boundary=b` are read, `multipart/form-datax; boundary=b` is
not); a charset other than `utf-8`, `utf8` or `iso-8859-1` outside a form or multipart type is
`invalid_charset`, and a form or multipart body real cannot read is `invalid_form_data`,
`invalid_arg_name` or `invalid_array_arg`. A multipart body is read as HHVM reads one, which real's
answers match: a part's name follows a urlencoded form's name rules but for the spaces, tabs and
line breaks after a `[`, which are dropped (`a[ b` is `a_b`, where a form's is `invalid_arg_name`),
its value is taken as sent, `+` and `%XX` included, and its `token` is read as a form's is; an
argument the body sends is read ahead of the same name in the query string.

A `GET`, `POST`, `PUT`, `PATCH` or `DELETE` to a path under `/slack/api` that is none of the methods
above is answered as real answers it, but for the requests the next paragraph names. A method
Slack's reference index (`docs.slack.dev/reference/methods.md`) lists is refused for its credential
(`not_authed`, `invalid_auth`), but for `oauth.access`, which answers `invalid_code`, and
`oauth.v2.access`, `oauth.v2.user.access` and `openid.connect.token`, which answer it too unless the
credential sent is refused. A token that resolves gets `missing_scope` on the methods
`backlot.routers.slack._MISSING_SCOPE` lists, with the scope real named as `needed` and, as
`provided`, the scopes the methods above accept, where real names the scopes the token holds. It
gets `not_an_enterprise` on the methods `backlot.routers.slack._NOT_AN_ENTERPRISE` lists, as real
answers a token that belongs to no Enterprise organization.
`channels.mark`, `groups.mark`, `im.mark`, `mpim.mark`, `im.list` and `mpim.list`, which the index
does not list, answer `method_deprecated` with real's message, and `invalid_auth` to a credential
that does not resolve. Any other name is `unknown_method` with `req_method`, whatever the
credential, `oauth.token` and the `apps.permissions` methods among them, and a path holding a byte
other than an ASCII letter, a digit or `.` is real's HTML 404 page, but for the escapes and the path
endings `backlot.routers.slack.path_escape_or_redirect` answers. A body real refuses is refused
ahead of the credential and of `unknown_method`, and not read on a path that names no method. Under
`PUT`, `PATCH`, `DELETE` and `OPTIONS` a body is refused only for a name (`invalid_arg_name`,
`invalid_array_arg`).

Real answers these otherwise. A caller whose token resolves is left to the router's
`{"detail": "Not Found"}` 404 on any other method the index lists, where real checks the token's
scopes or organization, but for those that answer `invalid_code`. `blocks.validate`, `oauth.v2.exchange` and
`tooling.tokens.rotate`, whose answer turns on the arguments sent, are left to the router, but for a
credential sent that does not resolve, which the first and last refuse as any method does, and a
`GET` of `blocks.validate`, which is `unsupported_http_method`. `/api/..` gets a page with nothing
on it, where real serves Slack's home page.

A POST whose form or multipart type names a charset is answered with real's `superfluous_charset`
warning, and one with a body under any other type that names none with `missing_charset`, each in
`warning` and in `response_metadata.warnings`. A body refused as above carries neither.

A body past 2,097,152 bytes to a path under `/slack/api/` is real's `413 Payload Too Large`, by any
of those verbs and by `HEAD`, whether or not the path names a method. As on real, a name starting
with `chat.postMessage`, `chat.update`, `files.upload`, `files.completeUploadExternal` or
`chat.unfurl` takes a longer one.

## Backlot's own endpoints

Not part of any vendor's API — Backlot's own.

| Endpoint | Notes |
|---|---|
| `/health` | Liveness, plus two corpus counts: `documents` is the root rows served, `source_documents` is what the corpus offered — smaller, because parsing turns one Slack transcript into many messages |
| `/_meta/users` | Every generated user with their token and groups, in `data/tokens.yaml`'s shape, plus an `s3_access_key_id` / `s3_secret_access_key` pair each, since S3 authenticates with SigV4 rather than a bearer token. Pick a token, send it to any service, and see that user's ACL-filtered view. This is also what `backlot mcp --user <email>` resolves a person through, so it is always served |
| `/_meta/credentials` | The shared Google-style OAuth client and the org service account, for connectors that configure with an OAuth client instead of a raw token. No per-user data — a user's refresh token is their bearer token from `/_meta/users` |
| `/_meta/openapi/{source}` | One source's slice of `/openapi.json`, with each operation named for its route and the GET/POST and Jira v2/v3 fidelity aliases collapsed to one operation each, ready to hand to `FastMCP.from_openapi()`. HEAD is dropped: a response with no body cannot answer the question that called it. S3 is here too — SigV4 signs each request, so the bridge signs rather than holding a fixed header |
| `/openapi.json` | FastAPI's own typed spec for the whole server |

`/_meta/users` and `/_meta/credentials` hand out working credentials in the clear — which is what
they are for on a server whose whole corpus is a fixture. See [auth.md](auth.md).
