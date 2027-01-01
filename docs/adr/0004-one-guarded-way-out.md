# Give the sandbox one guarded way out

The Coder has to call a model API, but anything that can reach the internet can leak code or fetch instructions. Each run that needs the model gets its own private Docker network, with no internet access and no route to the host. The only other member is a proxy, which allows a single API call and refuses everything else.

The API key stays in the proxy. The sandbox sends requests without one, and the proxy adds it.

## Why allowing the API's address is not enough

The model provider can contact other servers itself. A request can ask it to search the web, connect to a remote tool, or load an image from a URL, and a secret can travel in that URL. The proxy therefore reads each request and allows only listed fields, models, content types and tools.

## Alternatives considered

- **Firewall rules listing allowed addresses:** these cannot see inside a request, cannot hold the key, and go stale when addresses change.
- **A general proxy such as Squid:** it can allow a domain, but it cannot check an encrypted request without extra certificates, or count tokens.
- **Model calls made by the control plane:** the sandbox would need no network, but the agent would have to run in the control plane. We want the whole agent to be disposable.

## Consequences

- The API address is fixed in the code, so changing it needs a code review. The network is checked against what Docker reports, before the job starts and again when it ends. A change that is made and undone during a job is missed, and a change found at the end may already have been used.
- Every refusal is counted and returned to the control plane. Alerts on those counts are not built yet.
- The token limit is checked before each request using an estimate, then corrected with the real count. A run can slightly exceed it if the estimate is low. A spending limit set with the provider is still needed.
- The code an agent reads still goes to the model provider. Only use repositories where that is acceptable.
- The proxy itself can reach the internet, so a flaw in it matters. It uses only Python's standard library, runs under the same limits as a sandbox, and serves one run.
- The checks are written for Claude's Messages API. Another provider needs its own.
- A proxy whose run has crashed stops by itself, and the reaper removes it.
