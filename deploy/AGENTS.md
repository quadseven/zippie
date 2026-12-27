# deploy/: the home end, the hub and the phones' home end

Read the root `AGENTS.md` first: it says what a merge restarts and which files here are copies. This file lies one level above `oke/` so that a change to it starts no run. `oke/README.md` holds the prerequisites of the workflow.

- **A merge installs neither home end (#829).** `zippie-home` and `zippie-clienthome` are `dispatch` in `oke/targets.tsv`: start `deploy.oke-manifests.yml` with that name as `target`, after a run with `preview=true`. The start cuts every live connection through that home end, because the pod is `Recreate`, so the operator hears of it first. It applies all of `main`, not one commit. A scheduled run warns when one is behind `main`.
- **A merge does not install the packet colours (#805).** `zippie-home-packet` is `none` in the same table, so a start by hand does not apply it. The process reads the home port and drops the packets until it hands them on. The tunnel pod is a different workload and this change does not edit it.
- Every new entry in `oke/` needs a row in `oke/targets.tsv`, tooling too (`mode none`). Without it the render check fails. Before that check existed, the planner stopped after the merge and applied nothing (#100, #101).
- `oke/zippie-clienthome` mounts a client list from a Secret that is not in git. When the loader changes the shape of a record, the live Secret changes first and the image digest second. The other order crash-loops the pod, and the deploy goes red at `Verify rollouts` (#555, #573). The pinned image is older than the source today: the next digest also needs home's key file `home-key.pem` in place (#794). The example in the manifest's header is tested against the loader (#592).
- The home end, the hub and the phones' home end run one replica each on purpose; the comment beside `strategy` in each manifest says why.
- No job in `deploy.oke-manifests.yml` may declare an `environment:`. It changes the identity the cloud role trusts, and the apply fails with an access error that looks like a broken role.
- A public repo cannot use an action from a private one, and a job that runs only after some merges hides that for hours: the run is green because the job was skipped (#35).

## Home end

- `home/bond-server/zippie_home.py add-path` prints the new leg's private key once, on stdout, and does not add it to the saved `clients/<name>.client.json`. Throwing the output away leaves a live peer whose key nobody holds. Send stdout to a file with mode 600 and merge it into `client.paths` and `config.paths` of the bundle before the import.

## Hub

- A green deploy does not prove a hub change live: the step `Prove the cluster is running THIS commit's code` reads only `zippie-home` and passes without a look at the hub. Read `hub.py` in the ConfigMap that the running Deployment mounts, with `go-template` and `index`; `jsonpath` reads the dot in the file name as a separator and returns nothing.
- `hub/tests` read counters that another thread writes. Wait, with a limit, for the state itself; a test that read two counters in between failed at random (#14).
