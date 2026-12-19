# (Simplified) OpenSearch key rotation completed for all OpenRag tenants in Production.
Here is the synopsis of the procedure:

1. Delete the JWT secret in the opensearch-control namespace
2. The JWT secret is recreated with new JWT public / private keys
3. The above steps trigger a Job that cycles through each OpenRag tenant namespace and updates the OpenSearch pods with the new JWT public key
  - The Job has been know not to run sometimes - in which case we need to go into each individual OpenRag namespace and ‘re-create’ a Job (already existing) which updates OpenSearch pods with the JWT public key details

4. Perform a connection test to OpenSearch
  - Get a TOKEN value
  - Use Curl to connect to the open search service running in a particular OpenRag namespace

5. After the above steps are run for ALL OpenRag namespaces
  - Restart auth-server pods/deploy in the openrag-control namespace
  - Restart the intermediate-operator pod/deploy in openrag-control namespace

6. In each OpenRag tenant namespace: (Due to a bug, execute the following steps twice - delete secret / rollout restart)
  - Delete the c-xxx-opensearch-jwt secret
  - Rollout restart openrag-be (deployment)
    - Wait for OpenRag BE pod to reconnect to OpenSearch (openrag-be pod needs to go into Ready state and not log connection issues)