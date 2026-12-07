<?php
/**
 * Plugin Name: Genealogy development safeguards
 * Description: WordPress mail and indexing safeguards for the separate development site.
 */

if ( ! defined( 'ABSPATH' ) || ! defined( 'GENEALOGICAL_TREE_DEVELOP' )
		|| true !== GENEALOGICAL_TREE_DEVELOP ) {
	return;
}

if ( ! defined( 'DB_NAME' ) || 'wordpress_genealogie' !== DB_NAME ) {
	error_log( 'Genealogy development safeguards: unexpected database; refusing to run.' );
	wp_die( 'Genealogy development configuration is invalid.', 'Configuration error', array( 'response' => 503 ) );
}

add_filter(
	'pre_wp_mail',
	static function () {
		error_log( 'Genealogy development: WordPress email blocked.' );
		return false;
	},
	PHP_INT_MAX
);
add_filter(
	'option_active_plugins',
	static function ( $plugins ) {
		if ( ! is_array( $plugins ) ) {
			error_log( 'Genealogy development: invalid active plugin list; all plugins blocked.' );
			return array();
		}
		$allowed = 'genealogical-tree-develop/genealogical-tree.php';
		$blocked = array_diff( $plugins, array( $allowed ) );
		if ( $blocked ) {
			error_log( 'Genealogy development: non-development plugins blocked.' );
		}
		return array_values( array_intersect( $plugins, array( $allowed ) ) );
	},
	PHP_INT_MAX
);
add_filter( 'pre_option_blog_public', '__return_zero', PHP_INT_MAX );
add_filter(
	'wp_robots',
	static function ( $robots ) {
		unset( $robots['index'], $robots['follow'] );
		$robots['noindex'] = true;
		$robots['nofollow'] = true;
		return $robots;
	},
	PHP_INT_MAX
);
