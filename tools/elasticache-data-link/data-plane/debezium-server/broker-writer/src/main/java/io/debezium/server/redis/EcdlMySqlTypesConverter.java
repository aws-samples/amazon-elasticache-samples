package io.debezium.server.redis;

import java.sql.Types;
import java.util.Locale;
import java.util.Properties;

import org.apache.kafka.connect.data.SchemaBuilder;

import io.debezium.spi.converter.CustomConverter;
import io.debezium.spi.converter.RelationalColumn;

/**
 * MySQL columns whose CDC type depends on the keyword in the DDL (review MY-2).
 *
 * <p>At first start Debezium reads SHOW CREATE TABLE, which MySQL 8 prints as
 * {@code tinyint(1)} and {@code double}. A later DDL read from the binlog keeps
 * the user's keyword: {@code BOOLEAN} becomes a Kafka Connect boolean
 * ({@code true}/{@code false}) and {@code REAL} a 32-bit float. The loader reads
 * information_schema ({@code tinyint}, {@code double}) and writes {@code 1} and
 * the full double, so one column held two formats depending on which program
 * wrote the row, and a filter {@code active = 1} missed the CDC-written rows.
 *
 * <p>This converter sends a BOOL/BOOLEAN column as INT16 (1/0) and a REAL column
 * as FLOAT64, which is what the column holds and what the loader writes.
 */
public class EcdlMySqlTypesConverter implements CustomConverter<SchemaBuilder, RelationalColumn> {

    @Override
    public void configure(Properties props) {
    }

    @Override
    public void converterFor(RelationalColumn column, ConverterRegistration<SchemaBuilder> registration) {
        String type = column.typeName() == null ? "" : column.typeName().toUpperCase(Locale.ROOT);
        if (type.equals("BOOL") || type.equals("BOOLEAN") || column.jdbcType() == Types.BOOLEAN) {
            SchemaBuilder schema = SchemaBuilder.int16();
            registration.register(column.isOptional() ? schema.optional() : schema, EcdlMySqlTypesConverter::toShort);
        }
        else if (type.equals("REAL")) {
            SchemaBuilder schema = SchemaBuilder.float64();
            registration.register(column.isOptional() ? schema.optional() : schema, EcdlMySqlTypesConverter::toDouble);
        }
    }

    static Object toShort(Object v) {
        if (v == null) {
            return null;
        }
        if (v instanceof Boolean) {
            return (short) (((Boolean) v) ? 1 : 0);
        }
        if (v instanceof Number) {
            return ((Number) v).shortValue();
        }
        String s = v.toString().trim();
        if (s.equalsIgnoreCase("true")) {
            return (short) 1;
        }
        if (s.equalsIgnoreCase("false")) {
            return (short) 0;
        }
        return Short.valueOf(s);
    }

    static Object toDouble(Object v) {
        if (v == null) {
            return null;
        }
        if (v instanceof Number) {
            return ((Number) v).doubleValue();
        }
        return Double.valueOf(v.toString().trim());
    }
}
