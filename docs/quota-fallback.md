# Automatic quota fallback

In the node config, add an explicit map under the existing capacity table, for example

```toml
[queue.capacity]
quota_fallbacks = { glm = "minimax" }
```

Only enable an edge after testing the destination with that node's identity and verifying it has an independent quota pool, equivalent tool access and permission to process the workload. Omit special or restricted lanes. This is reactive to a classified provider quota or rate-limit failure. It does not poll billing meters or change a running task.

The first retry uses the mapped trio with normal admission checks and retry limits. Pinned models, role overrides, different agents or MCP profiles, missing models, same models and disabled targets keep normal backoff. No second hop. The queue.requeued event records from_trio and to_trio plus the original and successor IDs. To disable, remove the mapping and reload the node configuration. Already queued retries retain their selected trio.
