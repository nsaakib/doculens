# Deploy to Render and Vercel

The free deployment uses one Render Docker web service for FastAPI and its background worker, one static Vercel project for React, and externally managed PostgreSQL and private S3-compatible storage. Supabase can supply both the database and the storage bucket. Browser uploads go straight to Render.

## PostgreSQL and object storage

1. Create a Supabase project and enable the vector extension. Copy its IPv4-compatible session pooler connection string with SSL for the backend. [Supabase Postgres connections](https://supabase.com/docs/guides/database/connecting-to-postgres) · [Enable pgvector](https://supabase.com/docs/guides/database/extensions/pgvector)
2. Create a private bucket for original files. Copy the S3 endpoint and region from Storage settings, and generate an S3 access key pair. Store the keys in Render's environment settings. [Supabase S3 authentication](https://supabase.com/docs/guides/storage/s3/authentication)
3. Push the project source to the Git repository that Render and Vercel will use. The local data directory, local credentials and build output are excluded from Git.

## Render backend

Create a Render Blueprint from the repository. The root render.yaml selects the free service plan and prompts for the environment values below. Render supplies the service port and creates a workspace access token. [Render Blueprints](https://render.com/docs/infrastructure-as-code)

| Variable | Value |
| --- | --- |
| DOCULENS_DATABASE_URL | Server-side Supabase PostgreSQL session pooler connection string |
| DOCULENS_ALLOWED_ORIGINS | Exact Vercel HTTPS origin, such as https://your-doculens.vercel.app |
| DOCULENS_S3_ENDPOINT_URL | Supabase S3 endpoint, including its /storage/v1/s3 suffix |
| DOCULENS_S3_REGION | Region displayed by Supabase Storage |
| DOCULENS_S3_BUCKET | Private bucket name |
| DOCULENS_S3_ACCESS_KEY_ID | S3 access key ID |
| DOCULENS_S3_SECRET_ACCESS_KEY | S3 secret access key |
| DOCULENS_LLM_MODEL | Chat model for AI extraction, for example gpt-4o-mini. Leave empty for rules only. |
| DOCULENS_LLM_KEY | API key for that provider |
| DOCULENS_LLM_BASE_URL | OpenAI-compatible base URL. Empty means https://api.openai.com/v1. |

Use the intended Vercel project hostname when the Blueprint first prompts for DOCULENS_ALLOWED_ORIGINS. If Vercel assigns a different hostname, update the Render value and redeploy. Multiple trusted origins can be comma separated. Read DOCULENS_TOKEN in Render's private environment settings and use it to unlock the dashboard. Keep the PostgreSQL URL, storage keys and workspace token out of the frontend environment.

The free Blueprint sets DOCULENS_WORKERS to 0, which runs the background worker as a thread inside the API process. Both then share one copy of the bge-small embedding model, which is baked into the Docker image; a local test of this mode peaked at about 250 MiB. The Blueprint also sets a 47 MiB per-file upload limit, which fits Supabase Free's 50 MB object limit. The supplied 1,000-page synthetic benchmark PDF is approximately 1.5 MB. Larger PDFs require an S3 bucket/provider with a larger limit and a corresponding DOCULENS_MAX_FILE_MB value. Render Free may suspend a service after inactivity. The next request wakes it, and the PostgreSQL job queue and original files remain in external storage. [Supabase file limits](https://supabase.com/docs/guides/storage/uploads/file-limits) · [Render free service behavior](https://render.com/docs/free)

## Vercel frontend

Import the same repository as a Vite project. vercel.json sets the build command and output directory. Set VITE_API_BASE_URL to the Render HTTPS origin before deploying, for example https://doculens-api.onrender.com. The configured value includes the origin alone. After a change, redeploy Vercel to rebuild the frontend. [Vite on Vercel](https://vercel.com/docs/frameworks/frontend/vite)

## Verify after deployment

1. GET /api/health on Render should report PostgreSQL, pgvector and S3 storage. The health route skips the host check, so Render's internal probe is not rejected.

   If the deploy fails, open the service's Deploy and Logs tabs. Common causes: an S3 variable left empty (the app stops with DOCULENS_S3_BUCKET is required), or a Supabase direct connection string, which is IPv6-only and unreachable from Render; use the session pooler string instead.
2. Open the Vercel URL, unlock using the workspace token, upload a synthetic PDF and wait until it is processed.
3. Open the source preview and verify that search and comparison work. Restart or redeploy Render, then reopen the same preview to verify that the upload persisted.

The local SQLite migration tool supports the original directory-based workspace. A new hosted deployment starts with a fresh database and bucket.
