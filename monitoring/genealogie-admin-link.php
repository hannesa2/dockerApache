<?php
/**
 * Plugin Name: Genealogical Develop admin link
 * Description: Link from the existing WordPress admin to its separate genealogy development site.
 */

if ( ! defined( 'ABSPATH' ) ) {
	exit;
}

function genealogical_develop_ready( $marker ) {
	return ! is_link( $marker ) && is_file( $marker ) && is_readable( $marker );
}

function genealogical_develop_marker() {
	return '/etc/apache2/sites-enabled/.genealogie-admin-link-ready';
}

function genealogical_develop_target( $host, $ready ) {
	$targets = array(
		'dev.mxtracks.info'   => 'https://genealogie.mxtracks.info/wordpress/wp-admin/',
		'dev16.mxtracks.info' => 'https://genealogie16.mxtracks.info:8443/wordpress/wp-admin/',
	);
	return $ready && is_string( $host ) && isset( $targets[ $host ] ) ? $targets[ $host ] : null;
}

function genealogical_develop_add_menu( $host, $ready ) {
	$target = genealogical_develop_target( $host, $ready );
	if ( null === $target ) {
		return;
	}

	add_menu_page(
		'Genealogical Develop',
		'Genealogical Develop',
		'manage_options',
		'genealogical-develop-link',
		'',
		'dashicons-groups',
		5
	);

	global $menu;
	foreach ( $menu as &$item ) {
		if ( isset( $item[2] ) && 'genealogical-develop-link' === $item[2] ) {
			$item[2] = $target;
			break;
		}
	}
	unset( $item );
}

add_action(
	'admin_menu',
	static function () {
		genealogical_develop_add_menu(
			wp_parse_url( home_url(), PHP_URL_HOST ),
			genealogical_develop_ready( genealogical_develop_marker() )
		);
	}
);
