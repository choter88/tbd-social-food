-- latest extraction per post only, so re-extracted reels are not double counted
WITH cur AS (
  SELECT m.id mention_id, m.recommendation,
         lower(trim(m.restaurant_name)) || '|' || lower(trim(COALESCE(m.city,''))) pk
  FROM mentions m JOIN extractions e ON e.id = m.extraction_id
  WHERE e.id = (SELECT MAX(id) FROM extractions WHERE post_id = e.post_id)
)
SELECT 'dish stances mixed/avoid', COUNT(*) FROM items i JOIN cur ON cur.mention_id = i.mention_id WHERE i.stance IN ('mixed','avoid')
UNION ALL SELECT '  of which avoid', COUNT(*) FROM items i JOIN cur ON cur.mention_id = i.mention_id WHERE i.stance = 'avoid'
UNION ALL SELECT 'places with >=1 mixed/avoid dish', COUNT(DISTINCT cur.pk) FROM items i JOIN cur ON cur.mention_id = i.mention_id WHERE i.stance IN ('mixed','avoid')
UNION ALL SELECT '  of those, on the map (geocoded)', COUNT(DISTINCT cur.pk) FROM items i JOIN cur ON cur.mention_id = i.mention_id JOIN places p ON p.place_key = cur.pk WHERE i.stance IN ('mixed','avoid') AND p.lat IS NOT NULL
UNION ALL SELECT 'restaurant verdicts mixed/not_recommend', COUNT(*) FROM cur WHERE recommendation IN ('mixed','not_recommend')
UNION ALL SELECT 'places with >=1 such verdict', COUNT(DISTINCT pk) FROM cur WHERE recommendation IN ('mixed','not_recommend')
UNION ALL SELECT 'all places mentioned (for scale)', COUNT(DISTINCT pk) FROM cur;
