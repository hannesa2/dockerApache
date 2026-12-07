<?php
if ( ! defined( 'WP_CLI' ) || ! WP_CLI || ! defined( 'DB_NAME' )
		|| 'wordpress_genealogie' !== DB_NAME
		|| ! defined( 'GENEALOGICAL_TREE_DEVELOP' ) || true !== GENEALOGICAL_TREE_DEVELOP
		|| ! defined( 'WP_HOME' )
		|| ! in_array( WP_HOME, array(
			'https://genealogie.mxtracks.info/wordpress',
			'https://genealogie16.mxtracks.info:8443/wordpress',
		), true ) || is_multisite() ) {
	error_log( 'Genealogy domain audit refused an unexpected instance.' );
	exit( 1 );
}

global $wpdb;
$forbidden = array( 'dev.mxtracks.info' );
if ( 'https://genealogie16.mxtracks.info:8443/wordpress' === WP_HOME ) {
	$forbidden[] = 'genealogie.mxtracks.info';
}
$columns = $wpdb->get_results(
	"SELECT TABLE_NAME, COLUMN_NAME FROM information_schema.COLUMNS " .
	"WHERE TABLE_SCHEMA = DATABASE() AND DATA_TYPE IN " .
	"('char','varchar','tinytext','text','mediumtext','longtext','binary','varbinary'," .
	"'tinyblob','blob','mediumblob','longblob','json','enum','set')",
	ARRAY_A
);
if ( ! is_array( $columns ) || ! $columns || $wpdb->last_error ) {
	WP_CLI::error( 'Could not enumerate database columns: ' . $wpdb->last_error );
}

$remaining = array();
$required = array( $wpdb->posts . '.post_content' => false, $wpdb->options . '.option_value' => false );
foreach ( $columns as $column ) {
	$table = $column['TABLE_NAME'];
	$name = $column['COLUMN_NAME'];
	$key = $table . '.' . $name;
	if ( array_key_exists( $key, $required ) ) {
		$required[ $key ] = true;
	}
	$quoted_table = '`' . str_replace( '`', '``', $table ) . '`';
	$quoted_column = '`' . str_replace( '`', '``', $name ) . '`';
	$checks = array();
	foreach ( $forbidden as $domain ) {
		$checks[] = $wpdb->prepare(
			"LOCATE(BINARY %s, BINARY LOWER(CAST($quoted_column AS CHAR CHARACTER SET utf8mb4))) > 0",
			$domain
		);
	}
	$count = $wpdb->get_var( "SELECT COUNT(*) FROM $quoted_table WHERE " . implode( ' OR ', $checks ) );
	if ( null === $count || $wpdb->last_error ) {
		WP_CLI::error( 'Domain audit query failed for ' . $table . '.' . $name . ': ' . $wpdb->last_error );
	}
	if ( (int) $count > 0 ) {
		$remaining[] = $table . '.' . $name . ': ' . (int) $count . ' row(s)';
	}
}
if ( in_array( false, $required, true ) ) {
	WP_CLI::error( 'Could not inspect required WordPress content and options columns.' );
}
if ( $remaining ) {
	WP_CLI::error(
		'Source domain remains in copied database columns (values not shown): ' .
		implode( ', ', $remaining ) . '. Inspect the private seed before any publication.'
	);
}
WP_CLI::line( 'No literal source-domain references remain in text, binary or JSON database columns.' );
