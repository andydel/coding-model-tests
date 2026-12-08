Use immutable sorted segments and versioned manifests. At open, select a backend
and load the committed manifest. Readers pin a manifest and search segments
newest-first. Cache Bloom filters and indexes and fetch value blocks using local
reads or range GETs, respecting tombstones.

A shared format reduces maintenance and simplifies migration. A backend-specific
local WAL permits group fsync and lower write amplification, but creates a
separate recovery path. Start with shared segments and backend-specific publication.

Write the batch segment and manifest first. Locally fsync the new files and their
directories, rename the head atomically, then fsync the head directory before
acknowledging. Remotely upload the referenced objects, then conditionally PUT the
head against its old version. Acknowledge after confirmed publication and expose
the new snapshot to readers under a lock.

A crash before publication leaves orphan objects. A crash after durable
publication but before acknowledgement leaves a committed batch. Record a durable
batch ID in the commit history to deduplicate retries. Following a publication
timeout, block subsequent commits and read the head. If the batch ID is visible,
report success. If the old head is still present, retry the same conditional PUT
and reconcile a conflict by rereading. Reuse immutable object names and contents.

Compact into replacement segments and publish a new manifest. Delete obsolete
segments after the durable head advances and all affected reader pins release.
Small remote batches add request costs and RTTs for segment, manifest and head;
group writes before publication to amortise costs where latency allows.

Inject failures before and after each flush, rename and PUT, including PUTs
whose success response is lost. Verify acknowledged data survives restart,
batch IDs prevent duplicate effects, reader snapshots remain consistent during
compaction, and request counts and percentiles match workload expectations.
