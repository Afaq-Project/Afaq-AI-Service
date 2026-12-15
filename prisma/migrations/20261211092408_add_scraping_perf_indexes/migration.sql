-- CreateIndex
CREATE INDEX IF NOT EXISTS "scrape_operations_status_started_at_idx" ON "scrape_operations"("status", "started_at");

-- CreateIndex
CREATE INDEX IF NOT EXISTS "scrape_operations_started_at_idx" ON "scrape_operations"("started_at");

-- CreateIndex
CREATE INDEX IF NOT EXISTS "raw_listings_source_id_status_page_number_idx" ON "raw_listings"("source_id", "status", "page_number");

-- CreateIndex
CREATE INDEX IF NOT EXISTS "raw_listings_status_scraped_at_idx" ON "raw_listings"("status", "scraped_at");

-- CreateIndex
CREATE INDEX IF NOT EXISTS "raw_listings_retry_count_scraped_at_idx" ON "raw_listings"("retry_count", "scraped_at");

-- CreateIndex
CREATE INDEX IF NOT EXISTS "raw_grant_details_source_id_source_url_idx" ON "raw_grant_details"("source_id", "source_url");

-- CreateIndex
CREATE INDEX IF NOT EXISTS "raw_grant_details_listing_id_idx" ON "raw_grant_details"("listing_id");

-- CreateIndex
CREATE INDEX IF NOT EXISTS "raw_grant_details_status_scraped_at_idx" ON "raw_grant_details"("status", "scraped_at");

-- CreateIndex
CREATE INDEX IF NOT EXISTS "raw_grant_details_retry_count_scraped_at_idx" ON "raw_grant_details"("retry_count", "scraped_at");
