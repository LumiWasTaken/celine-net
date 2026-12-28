-- The "code" lock counts per client address, like "secret", so an external address
-- cannot lock the owner's setup or recovery codes. Clear legacy global code locks.
DELETE FROM locks WHERE kind = 'code' AND addr = '';
