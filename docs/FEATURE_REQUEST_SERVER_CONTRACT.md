# Feature Request — server contract

Help → Feature Request / 新功能请求 (`gui/dialogs/feature_request_dialog.py`)
sends the user's text to the cloud, and the cloud files it as a GitHub issue.
The client half is built. This is the server half; implement it in the private
backend repo, not here. Until it is deployed the dialog reports that the request
was not sent and keeps the user's text.

## GraphQL (same shape on both backends)

```graphql
input FeatureRequestInput {
  title: String!          # one line, at most 120 characters
  description: String!    # plain text, at most 20000 characters
  importance: String      # must_have | important | nice_to_have
  appVersion: String
}
type FeatureRequestResult { success: Boolean!, message: String }

extend type Mutation {
  submitFeatureRequest(input: FeatureRequestInput!): FeatureRequestResult
}
```

Auth is the user's bearer token, as for `requestDebug`. The client sends no
owner: take it from the verified identity, and refuse anonymous calls.

## Behaviour

- `success: true` means the request is safe: the issue exists, or the request is
  stored and will be filed. If neither is true return `success: false` with a
  `message`, which is shown to the user. (The bug-report issue is best-effort
  because its zip is already stored; here the text exists nowhere else.)
- The client gives up after 30 s and the user may press Submit again. Treat the
  same owner + title + description within 24 h as the same request: answer
  `success: true` without filing a second issue.
- Re-check lengths and an allowlist for `importance`; limit requests per owner.

## The GitHub issue

- Repo: the PRIVATE queue repo the bug reports use (`DEBUG_QUEUE_REPO`), never
  the public one. Customers may type names, phone numbers or shop details.
- Labels: `feature-request`, plus `importance:<value>`. **Not `debug-log`**: that
  label starts the log-analysis agent.
- Title: `feature: <title>`. Body: description, importance, app version, owner id.
- The text is untrusted. Put it in a fenced block with a fence longer than any
  run of backticks in it, so `@name` and `#123` do not notify or link, and never
  give it to an agent as instructions.

## Check

Submit from the app; one issue appears with the right labels, no analysis run
starts, and submitting the same text again adds no second issue.
