<?php
/**
 * Read-only inventory for a future genealogy reset, run with WP-CLI.
 */
if ( ! defined( 'WP_CLI' ) || ! WP_CLI ) {
	error_log( 'Genealogy inventory must run via WP-CLI.' );
	exit( 1 );
}
if ( ! defined( 'DB_NAME' ) || 'wordpress_genealogie' !== DB_NAME
		|| ! defined( 'GENEALOGICAL_TREE_DEVELOP' ) || true !== GENEALOGICAL_TREE_DEVELOP
		|| ! defined( 'WP_HOME' )
		|| ! in_array(
			WP_HOME,
			array( 'https://genealogie.mxtracks.info/wordpress', 'https://genealogie16.mxtracks.info:8443/wordpress' ),
			true
		)
		|| is_multisite() ) {
	WP_CLI::error( 'Refusing inventory: unexpected WordPress instance.' );
}

global $wpdb;

$query = static function ( $sql ) use ( $wpdb ) {
	$rows = $wpdb->get_results( $sql, ARRAY_A );
	if ( null === $rows || $wpdb->last_error ) {
		WP_CLI::error( 'Inventory database query failed: ' . $wpdb->last_error );
	}
	return $rows;
};

$posts = $query(
	"SELECT ID, post_type FROM {$wpdb->posts} WHERE post_type IN ('gt-member', 'gt-family', 'gt-tree')"
);
$post_ids = array();
$counts = array( 'gt-member' => 0, 'gt-family' => 0, 'gt-tree' => 0 );
foreach ( $posts as $post ) {
	$post_ids[ (int) $post['ID'] ] = true;
	++$counts[ $post['post_type'] ];
}

$children = $query(
	"SELECT c.ID, c.post_type, c.post_parent, p.post_type AS parent_type " .
	"FROM {$wpdb->posts} c INNER JOIN {$wpdb->posts} p ON c.post_parent = p.ID " .
	"LEFT JOIN {$wpdb->posts} original ON original.ID = p.post_parent " .
	"WHERE p.post_type IN ('gt-member', 'gt-family', 'gt-tree') " .
	"OR (p.post_type = 'revision' AND original.post_type IN ('gt-member', 'gt-family', 'gt-tree'))"
);
$revision_ids = array();
$unsupported_children = array();
foreach ( $children as $child ) {
	$id = (int) $child['ID'];
	if ( 'revision' === $child['post_type'] && 'revision' !== $child['parent_type'] ) {
		$revision_ids[ $id ] = true;
	} elseif ( 'revision' === $child['parent_type'] ) {
		if ( 'attachment' !== $child['post_type'] ) {
			$unsupported_children[ $id ] = $child['post_type'];
		}
	} elseif ( ! in_array( $child['post_type'], array( 'gt-member', 'gt-family', 'gt-tree', 'attachment' ), true ) ) {
		$unsupported_children[ $id ] = $child['post_type'];
	}
}

$attachments = $query( "SELECT ID, post_parent FROM {$wpdb->posts} WHERE post_type = 'attachment'" );
$attachment_ids = array();
$candidates = array();
foreach ( $attachments as $attachment ) {
	$id = (int) $attachment['ID'];
	$attachment_ids[ $id ] = true;
	if ( isset( $post_ids[ (int) $attachment['post_parent'] ] )
			|| isset( $revision_ids[ (int) $attachment['post_parent'] ] ) ) {
		$candidates[ $id ] = true;
	}
}

$unknown_gallery_values = 0;
$missing_attachment_ids = array();
$metadata = $query(
	"SELECT m.meta_key, m.meta_value FROM {$wpdb->postmeta} m " .
	"INNER JOIN {$wpdb->posts} p ON p.ID = m.post_id " .
	"WHERE p.post_type IN ('gt-member', 'gt-family', 'gt-tree') " .
	"AND m.meta_key IN ('_thumbnail_id', 'some_custom_gallery')"
);
foreach ( $metadata as $meta ) {
	$value = maybe_unserialize( $meta['meta_value'] );
	if ( is_array( $value ) ) {
		$parts = $value;
	} elseif ( is_string( $value ) || is_int( $value ) ) {
		$parts = explode( ',', (string) $value );
	} else {
		++$unknown_gallery_values;
		continue;
	}
	foreach ( $parts as $part ) {
		if ( ! is_string( $part ) && ! is_int( $part ) ) {
			++$unknown_gallery_values;
			continue;
		}
		$part = trim( (string) $part );
		if ( '' === $part ) {
			continue;
		}
		if ( ! ctype_digit( $part ) || (int) $part <= 0 ) {
			++$unknown_gallery_values;
			continue;
		}
		$id = (int) $part;
		if ( isset( $attachment_ids[ $id ] ) ) {
			$candidates[ $id ] = true;
		} else {
			$missing_attachment_ids[ $id ] = true;
		}
	}
}

$terms = $query(
	"SELECT t.term_id, t.term_taxonomy_id FROM {$wpdb->term_taxonomy} t " .
	"WHERE t.taxonomy = 'gt-family-group'"
);
$shared_terms = $query(
	"SELECT DISTINCT g.term_id FROM {$wpdb->term_taxonomy} g " .
	"INNER JOIN {$wpdb->term_taxonomy} other ON other.term_id = g.term_id " .
	"AND other.term_taxonomy_id <> g.term_taxonomy_id WHERE g.taxonomy = 'gt-family-group'"
);
$relationships = $query(
	"SELECT r.object_id, r.term_taxonomy_id FROM {$wpdb->term_relationships} r " .
	"INNER JOIN {$wpdb->term_taxonomy} t ON t.term_taxonomy_id = r.term_taxonomy_id " .
	"WHERE t.taxonomy = 'gt-family-group'"
);
$other_term_relationships = 0;
foreach ( $relationships as $relationship ) {
	if ( ! isset( $post_ids[ (int) $relationship['object_id'] ] ) ) {
		++$other_term_relationships;
	}
}

$candidate_ids = array_keys( $candidates );
$missing_ids = array_keys( $missing_attachment_ids );
sort( $candidate_ids, SORT_NUMERIC );
sort( $missing_ids, SORT_NUMERIC );
$shared_term_ids = array_map( 'intval', array_column( $shared_terms, 'term_id' ) );
sort( $shared_term_ids, SORT_NUMERIC );
ksort( $unsupported_children, SORT_NUMERIC );
$report = array(
	'mode' => 'read-only',
	'database' => DB_NAME,
	'post_counts' => $counts,
	'genealogy_revision_count' => count( $revision_ids ),
	'unsupported_child_post_types_by_id' => (object) $unsupported_children,
	'family_group_count' => count( $terms ),
	'shared_family_group_term_ids' => $shared_term_ids,
	'family_group_relationships_to_other_objects' => $other_term_relationships,
	'attachment_candidate_ids' => $candidate_ids,
	'missing_attachment_ids' => $missing_ids,
	'unrecognized_media_values' => $unknown_gallery_values,
	'media_policy' => 'retain all; references and ownership are not fully determined',
	'warning' => 'Queries are not a point-in-time snapshot. No data was changed; this is not a reset, backup, restore or reseed.',
);
$json = wp_json_encode( $report, JSON_PRETTY_PRINT | JSON_UNESCAPED_SLASHES );
if ( false === $json ) {
	WP_CLI::error( 'Could not encode inventory.' );
}
WP_CLI::line( $json );
