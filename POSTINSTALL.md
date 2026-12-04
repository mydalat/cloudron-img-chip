The app starts without S3 keys and shows "S3 not configured" until they are set:

```
cloudron env set --app $CLOUDRON-APP-DOMAIN S3_ACCESS_KEY=<access key> S3_SECRET_KEY=<secret key>
```

Optional: importing from public Google Drive links needs a Google Drive API key (Drive API enabled, key restricted to that API):

```
cloudron env set --app $CLOUDRON-APP-DOMAIN GDRIVE_API_KEY=<api key>
```

Optional: the Shared Drive service account (`GDRIVE_SA_JSON_B64`) imports with Viewer access; sending files up with «Lên Drive» needs Contributor on the target Shared Drive. Default upload folders are set in `/app/data/env.sh`.

Non-secret settings (endpoint, bucket, limits) live in `/app/data/env.sh`. Restart the app after editing it.
