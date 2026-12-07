<?php
define( 'WP_CLI', true );
define( 'DB_NAME', 'wordpress_genealogie' );
define( 'GENEALOGICAL_TREE_DEVELOP', true );
define( 'WP_HOME', 'https://genealogie.mxtracks.info/wordpress' );
define( 'ARRAY_A', 'ARRAY_A' );

class WP_CLI {
	public static $output;
	public static function error( $message ) {
		throw new RuntimeException( $message );
	}
	public static function line( $message ) {
		self::$output = $message;
	}
}

function is_multisite() { return false; }
function wp_json_encode( $data, $flags ) { return json_encode( $data, $flags ); }
function maybe_unserialize( $value ) {
	if ( str_starts_with( $value, 'a:' ) ) {
		return unserialize( $value );
	}
	return $value;
}

class FakeDb {
	public $posts = 'wp_posts';
	public $postmeta = 'wp_postmeta';
	public $term_taxonomy = 'wp_term_taxonomy';
	public $term_relationships = 'wp_term_relationships';
	public $last_error = '';
	public function get_results( $sql, $format ) {
		if ( str_contains( $sql, 'SELECT ID, post_type' ) ) {
			return array(
				array( 'ID' => '1', 'post_type' => 'gt-member' ),
				array( 'ID' => '2', 'post_type' => 'gt-family' ),
			);
		}
		if ( str_contains( $sql, 'SELECT ID, post_parent' ) ) {
			return array(
				array( 'ID' => '10', 'post_parent' => '1' ),
				array( 'ID' => '11', 'post_parent' => '7' ),
				array( 'ID' => '12', 'post_parent' => '3' ),
			);
		}
		if ( str_contains( $sql, 'SELECT c.ID' ) ) {
			return array(
				array( 'ID' => '3', 'post_type' => 'revision', 'post_parent' => '1', 'parent_type' => 'gt-member' ),
				array( 'ID' => '12', 'post_type' => 'attachment', 'post_parent' => '3', 'parent_type' => 'revision' ),
				array( 'ID' => '4', 'post_type' => 'page', 'post_parent' => '1', 'parent_type' => 'gt-member' ),
				array( 'ID' => '5', 'post_type' => 'revision', 'post_parent' => '3', 'parent_type' => 'revision' ),
			);
		}
		if ( str_contains( $sql, 'SELECT m.meta_key' ) ) {
			return array(
				array( 'meta_key' => 'some_custom_gallery', 'meta_value' => '10,11,99' ),
				array( 'meta_key' => '_thumbnail_id', 'meta_value' => 'broken' ),
			);
		}
		if ( str_contains( $sql, 'SELECT t.term_id' ) ) {
			return array( array( 'term_id' => '2', 'term_taxonomy_id' => '3' ) );
		}
		if ( str_contains( $sql, 'SELECT DISTINCT g.term_id' ) ) {
			return array( array( 'term_id' => '2' ) );
		}
		if ( str_contains( $sql, 'SELECT r.object_id' ) ) {
			return array(
				array( 'object_id' => '1', 'term_taxonomy_id' => '3' ),
				array( 'object_id' => '7', 'term_taxonomy_id' => '3' ),
			);
		}
		throw new RuntimeException( 'Unexpected SQL: ' . $sql );
	}
}

$wpdb = new FakeDb();
require __DIR__ . '/../monitoring/genealogie-reset-inventory.php';
$result = json_decode( WP_CLI::$output, true, 512, JSON_THROW_ON_ERROR );
if ( $result['mode'] !== 'read-only'
		|| $result['post_counts'] !== array( 'gt-member' => 1, 'gt-family' => 1, 'gt-tree' => 0 )
		|| $result['genealogy_revision_count'] !== 1
		|| $result['unsupported_child_post_types_by_id'] !== array( '4' => 'page', '5' => 'revision' )
		|| $result['shared_family_group_term_ids'] !== array( 2 )
		|| $result['attachment_candidate_ids'] !== array( 10, 11, 12 )
		|| $result['missing_attachment_ids'] !== array( 99 )
		|| $result['unrecognized_media_values'] !== 1
		|| $result['family_group_relationships_to_other_objects'] !== 1 ) {
	throw new RuntimeException( 'Unexpected inventory: ' . WP_CLI::$output );
}
echo "Genealogy reset inventory checks passed.\n";
