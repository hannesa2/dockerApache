<?php

define( 'ABSPATH', '/test/' );
$filters = array();

function add_filter( $hook, $callback, $priority = 10 ) {
	global $filters;
	$filters[ $hook ] = array( $callback, $priority );
}
function wp_die( $message, $title, $args ) {
	throw new RuntimeException( $message );
}
function __return_zero() {
	return 0;
}
$mode = $argv[1] ?? '';
if ( 'inactive' !== $mode ) {
	define( 'GENEALOGICAL_TREE_DEVELOP', true );
	define( 'DB_NAME', 'wrong-db' === $mode ? 'wordpress' : 'wordpress_genealogie' );
}
try {
	require __DIR__ . '/../monitoring/genealogie-safety.php';
	if ( 'wrong-db' === $mode ) {
		throw new RuntimeException( 'Wrong database was accepted.' );
	}
} catch ( RuntimeException $error ) {
	if ( 'wrong-db' === $mode && 'Genealogy development configuration is invalid.' === $error->getMessage() ) {
		exit( 0 );
	}
	throw $error;
}
if ( 'inactive' === $mode ) {
	if ( $filters ) {
		throw new RuntimeException( 'Safeguards must not modify an unrelated site.' );
	}
	exit( 0 );
}
$robots = $filters['wp_robots'][0]( array( 'index' => true, 'follow' => true ) );
$active = $filters['option_active_plugins'][0](
	array( 'genealogical-tree-pro/genealogical-tree.php',
		'genealogical-tree-develop/genealogical-tree.php', 'smtp/smtp.php' )
);
if ( count( $filters ) !== 4 || $filters['pre_wp_mail'][0]( null ) !== false
		|| $filters['pre_wp_mail'][1] !== PHP_INT_MAX
		|| $active !== array( 'genealogical-tree-develop/genealogical-tree.php' )
		|| $filters['option_active_plugins'][0]( 'invalid' ) !== array()
		|| $filters['pre_option_blog_public'][0]() !== 0
		|| empty( $robots['noindex'] ) || empty( $robots['nofollow'] )
		|| isset( $robots['index'] ) || isset( $robots['follow'] ) ) {
	throw new RuntimeException( 'Genealogy safeguards are incomplete.' );
}
echo "Genealogy safety checks passed.\n";
