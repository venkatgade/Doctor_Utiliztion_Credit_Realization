#!/bin/bash
# Data generation is intentionally disabled. The EDNS dataset must remain stable so API totals
# continue to reconcile exactly across screens and endpoints.

# Cache warm remains safe: it reads the latest stored run and does not mutate canonical data.
docker exec performance-web python3 manage.py warm_edns_cache --quiet
