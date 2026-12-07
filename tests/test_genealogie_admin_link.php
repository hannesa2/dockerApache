<?php

define( 'ABSPATH', '/test/' );
$hooks = array();
$menu  = array();
$home  = 'https://dev.mxtracks.info/wordpress';

function add_action( $hook, $callback ) {
	global $hooks;
	$hooks[ $hook ] = $callback;
}
function home_url() {
	global $home;
	return $home;
}
function wp_parse_url( $url, $component ) {
	return parse_url( $url, $component );
}
function add_menu_page( $title, $label, $capability, $slug, $callback, $icon, $position ) {
	global $menu;
	$menu[] = array( $label, $capability, $slug, $title, '', '', $icon );
}

require __DIR__ . '/../monitoring/genealogie-admin-link.php';
if ( '/etc/apache2/sites-enabled/.genealogie-admin-link-ready' !== genealogical_develop_marker() ) {
	throw new RuntimeException( 'The admin link must not use the shared vhost readiness marker.' );
}
$marker = tempnam( sys_get_temp_dir(), 'genealogy-ready-' );
if ( false === $marker ) {
	throw new RuntimeException( 'Cannot create test marker.' );
}
unlink( $marker );
if ( genealogical_develop_ready( $marker ) ) {
	throw new RuntimeException( 'Missing readiness marker must not enable the link.' );
}
touch( $marker );
if ( ! genealogical_develop_ready( $marker ) ) {
	throw new RuntimeException( 'Regular readiness marker must enable the link.' );
}
$link = $marker . '-link';
symlink( $marker, $link );
if ( genealogical_develop_ready( $link ) ) {
	throw new RuntimeException( 'Symlinked readiness marker must not enable the link.' );
}
unlink( $link );
unlink( $marker );
foreach ( array(
	'https://dev.mxtracks.info/wordpress' => 'https://genealogie.mxtracks.info/wordpress/wp-admin/',
	'https://dev16.mxtracks.info:8443/wordpress' => 'https://genealogie16.mxtracks.info:8443/wordpress/wp-admin/',
) as $url => $expected ) {
	$home = $url;
	$menu = array();
	$host = wp_parse_url( $home, PHP_URL_HOST );
	genealogical_develop_add_menu( $host, false );
	if ( $menu ) {
		throw new RuntimeException( 'Unready genealogy site must not be linked.' );
	}
	genealogical_develop_add_menu( $host, true );
	if ( count( $menu ) !== 1 || $menu[0][0] !== 'Genealogical Develop'
			|| $menu[0][1] !== 'manage_options' || $menu[0][2] !== $expected ) {
		throw new RuntimeException( 'Unexpected genealogy admin link for ' . $url );
	}
}
$home = 'https://www.mxtracks.info/wordpress';
if ( null !== genealogical_develop_target( wp_parse_url( $home, PHP_URL_HOST ), true ) ) {
	throw new RuntimeException( 'The link must not appear on an unrelated WordPress site.' );
}
$home = 'https://dev.mxtracks.info/wordpress';
$menu = array();
if ( ! genealogical_develop_ready( genealogical_develop_marker() ) ) {
	$hooks['admin_menu']();
	if ( $menu ) {
		throw new RuntimeException( 'The admin link must not appear before publication.' );
	}
}
echo "Genealogy admin link checks passed.\n";
