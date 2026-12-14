package io.debezium.server.redis;

import java.sql.Types;
import java.util.OptionalInt;
import java.util.Properties;

import org.apache.kafka.connect.data.Schema;
import org.apache.kafka.connect.data.SchemaBuilder;

import io.debezium.spi.converter.CustomConverter;
import io.debezium.spi.converter.RelationalColumn;

/** Review MY-2: BOOLEAN and REAL columns declared in DDL read from the binlog. */
public class EcdlMySqlTypesConverterTest {

    static int failed;
    static int passed;

    static void check(String name, boolean ok, String detail) {
        if (ok) {
            passed++;
        }
        else {
            failed++;
            System.out.println("FAIL " + name + ": " + detail);
        }
    }

    static RelationalColumn column(String typeName, int jdbcType, boolean optional) {
        return new RelationalColumn() {
            public int jdbcType() { return jdbcType; }
            public int nativeType() { return jdbcType; }
            public String typeName() { return typeName; }
            public String typeExpression() { return typeName; }
            public OptionalInt length() { return OptionalInt.empty(); }
            public OptionalInt scale() { return OptionalInt.empty(); }
            public boolean isOptional() { return optional; }
            public Object defaultValue() { return null; }
            public boolean hasDefaultValue() { return false; }
            public String name() { return "c"; }
            public String dataCollection() { return "db.t"; }
        };
    }

    static final class Captured {
        SchemaBuilder schema;
        CustomConverter.Converter converter;
    }

    static Captured register(RelationalColumn c) {
        Captured got = new Captured();
        EcdlMySqlTypesConverter conv = new EcdlMySqlTypesConverter();
        conv.configure(new Properties());
        conv.converterFor(c, (schema, converter) -> {
            got.schema = schema;
            got.converter = converter;
        });
        return got;
    }

    public static void main(String[] args) {
        Captured b = register(column("BOOLEAN", Types.BOOLEAN, true));
        check("boolean.int16", b.schema != null && b.schema.type() == Schema.Type.INT16, String.valueOf(b.schema));
        check("boolean.optional", b.schema != null && b.schema.isOptional(), "required");
        check("boolean.true-is-1", Short.valueOf((short) 1).equals(b.converter.convert(Boolean.TRUE)), "");
        check("boolean.false-is-0", Short.valueOf((short) 0).equals(b.converter.convert(Boolean.FALSE)), "");
        check("boolean.int-from-binlog", Short.valueOf((short) 1).equals(b.converter.convert(1)), "");
        check("boolean.null", b.converter.convert(null) == null, "not null");
        Captured bool = register(column("BOOL", Types.BIT, false));
        check("bool.keyword", bool.schema != null && bool.schema.type() == Schema.Type.INT16
                && !bool.schema.isOptional(), String.valueOf(bool.schema));

        Captured r = register(column("REAL", Types.REAL, true));
        check("real.float64", r.schema != null && r.schema.type() == Schema.Type.FLOAT64, String.valueOf(r.schema));
        Object d = r.converter.convert(1.23456789d);
        check("real.full-double", Double.valueOf(1.23456789d).equals(d), String.valueOf(d));

        check("tinyint-untouched", register(column("TINYINT", Types.SMALLINT, true)).schema == null, "registered");
        check("float-untouched", register(column("FLOAT", Types.FLOAT, true)).schema == null, "registered");
        check("double-untouched", register(column("DOUBLE", Types.DOUBLE, true)).schema == null, "registered");

        System.out.println("EcdlMySqlTypesConverterTest: " + passed + " checks passed" + (failed > 0 ? ", " + failed + " FAILED" : ""));
        if (failed > 0) {
            System.exit(1);
        }
    }
}
