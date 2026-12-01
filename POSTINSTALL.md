The app starts without S3 keys and shows "S3 not configured" until they are set:

```
cloudron env set --app $CLOUDRON-APP-DOMAIN S3_ACCESS_KEY=<access key> S3_SECRET_KEY=<secret key>
```

Non-secret settings (endpoint, bucket, limits) live in `/app/data/env.sh`. Restart the app after editing it.
