import datetime
import re
import warnings

from peewee import *
from peewee import DeferredForeignKey
from playhouse.reflection import *

from .base import IS_CRDB
from .base import IS_CYSQLITE
from .base import IS_MYSQL
from .base import IS_ORACLE_MYSQL
from .base import IS_SQLITE
from .base import ModelTestCase
from .base import TestModel
from .base import requires_postgresql
from .base import requires_sqlite
from .base import skip_if
from .base_models import Tweet
from .base_models import User


class ColTypes(TestModel):
    f1 = BigIntegerField(index=True)
    f2 = BlobField()
    f3 = BooleanField()
    f4 = CharField(max_length=50)
    f5 = DateField()
    f6 = DateTimeField()
    f7 = DecimalField()
    f8 = DoubleField()
    f9 = FloatField()
    f10 = IntegerField(unique=True)
    f11 = AutoField()
    f12 = TextField()
    f13 = TimeField()

    class Meta:
        indexes = (
            (('f10', 'f11'), True),
            (('f11', 'f8', 'f13'), False),
        )


class Nullable(TestModel):
    nullable_cf = CharField(null=True)
    nullable_if = IntegerField(null=True)


class RelModel(TestModel):
    col_types = ForeignKeyField(ColTypes, backref='foo')
    col_types_nullable = ForeignKeyField(ColTypes, null=True)


class FKPK(TestModel):
    col_types = ForeignKeyField(ColTypes, primary_key=True)


class Underscores(TestModel):
    _id = AutoField()
    _name = CharField()


class Category(TestModel):
    name = CharField(max_length=10)
    parent = ForeignKeyField('self', null=True)


class Nugget(TestModel):
    category_id = ForeignKeyField(Category, column_name='category_id')
    category = CharField()


class BaseReflectionTestCase(ModelTestCase):
    def setUp(self):
        super(BaseReflectionTestCase, self).setUp()
        self.introspector = Introspector.from_database(self.database)


class TestReflection(BaseReflectionTestCase):
    requires = [ColTypes, Nullable, RelModel, FKPK, Underscores, Category,
                Nugget]

    def test_column_map_not_shared_with_class(self):
        metadata = self.introspector.metadata
        self.assertIsNot(metadata.column_map, type(metadata).column_map)
        metadata.column_map['__fake__'] = TextField
        self.assertNotIn('__fake__', type(metadata).column_map)
        del metadata.column_map['__fake__']

    def test_generate_models(self):
        models = self.introspector.generate_models()
        self.assertTrue(set((
            'category',
            'col_types',
            'fkpk',
            'nugget',
            'nullable',
            'rel_model',
            'underscores')).issubset(set(models)))

        def assertIsInstance(obj, klass):
            self.assertTrue(isinstance(obj, klass))

        category = models['category']
        self.assertEqual(
            sorted(category._meta.fields),
            ['id', 'name', 'parent'])
        assertIsInstance(category.id, AutoField)
        assertIsInstance(category.name, CharField)
        assertIsInstance(category.parent, ForeignKeyField)
        self.assertEqual(category.parent.rel_model, category)

        fkpk = models['fkpk']
        self.assertEqual(sorted(fkpk._meta.fields), ['col_types'])
        assertIsInstance(fkpk.col_types, ForeignKeyField)
        self.assertEqual(fkpk.col_types.rel_model, models['col_types'])
        self.assertTrue(fkpk.col_types.primary_key)

        relmodel = models['rel_model']
        self.assertEqual(
            sorted(relmodel._meta.fields),
            ['col_types', 'col_types_nullable', 'id'])
        assertIsInstance(relmodel.col_types, ForeignKeyField)
        assertIsInstance(relmodel.col_types_nullable, ForeignKeyField)
        self.assertFalse(relmodel.col_types.null)
        self.assertTrue(relmodel.col_types_nullable.null)
        self.assertEqual(relmodel.col_types.rel_model,
                         models['col_types'])
        self.assertEqual(relmodel.col_types_nullable.rel_model,
                         models['col_types'])

    @requires_sqlite
    def test_generate_models_indexes(self):
        models = self.introspector.generate_models()

        self.assertEqual(models['fkpk']._meta.indexes, [])
        self.assertEqual(models['rel_model']._meta.indexes, [])
        self.assertEqual(models['category']._meta.indexes, [])

        col_types = models['col_types']
        indexed = set(['f1'])
        unique = set(['f10'])
        for field in col_types._meta.sorted_fields:
            self.assertEqual(field.index, field.name in indexed)
            self.assertEqual(field.unique, field.name in unique)
        indexes = col_types._meta.indexes
        self.assertEqual(sorted(indexes), [
            (['f10', 'f11'], True),
            (['f11', 'f8', 'f13'], False),
        ])

    def test_table_subset(self):
        models = self.introspector.generate_models(table_names=[
            'category',
            'col_types',
            'foobarbaz'])
        self.assertEqual(sorted(models.keys()), ['category', 'col_types'])

    @requires_sqlite
    def test_sqlite_fk_re(self):
        user_id_tests = [
            'FOREIGN KEY("user_id") REFERENCES "users"("id")',
            'FOREIGN KEY(user_id) REFERENCES users(id)',
            'FOREIGN KEY  ([user_id])  REFERENCES  [users]  ([id])',
            '"user_id" NOT NULL REFERENCES "users" ("id")',
            'user_id not null references users (id)',
        ]
        fk_pk_tests = [
            ('"col_types_id" INTEGER NOT NULL PRIMARY KEY REFERENCES '
             '"coltypes" ("f11")'),
            'FOREIGN KEY ("col_types_id") REFERENCES "coltypes" ("f11")',
        ]
        regex = SqliteMetadata.re_foreign_key

        for test in user_id_tests:
            match = re.search(regex, test, re.I)
            self.assertEqual(match.groups(), (
                'user_id', 'users', 'id',
            ))

        for test in fk_pk_tests:
            match = re.search(regex, test, re.I)
            self.assertEqual(match.groups(), (
                'col_types_id', 'coltypes', 'f11',
            ))

    @skip_if(not IS_ORACLE_MYSQL, 'requires mysql (mariadb reports longtext)')
    def test_mysql_json_maps_to_core_field(self):
        self.database.execute_sql('drop table if exists rj')
        self.database.execute_sql(
            'create table rj (id integer not null primary key '
            'auto_increment, data json)')
        try:
            models = self.introspector.generate_models(table_names=['rj'])
            field = models['rj']._meta.fields['data']
            self.assertTrue(isinstance(field, JSONField))
            self.assertFalse(self.introspector.metadata.requires_extension)
        finally:
            self.database.execute_sql('drop table rj')

    def test_make_column_name(self):
        # Tests for is_foreign_key=False.
        tests = (
            ('Column', 'column'),
            ('Foo_id', 'foo_id'),
            ('foo_id', 'foo_id'),
            ('foo_id_id', 'foo_id_id'),
            ('foo', 'foo'),
            ('_id', '_id'),
            ('a123', 'a123'),
            ('and', 'and_'),
            ('Class', 'class_'),
            ('Class_ID', 'class_id'),
            ('camelCase', 'camel_case'),
            ('ABCdefGhi', 'ab_cdef_ghi'),
        )
        for col_name, expected in tests:
            self.assertEqual(
                self.introspector.make_column_name(col_name), expected)

        # Tests for is_foreign_key=True.
        tests = (
            ('Foo_id', 'foo'),
            ('foo_id', 'foo'),
            ('foo_id_id', 'foo_id'),
            ('foo', 'foo'),
            ('_id', '_id'),
            ('a123', 'a123'),
            ('and', 'and_'),
            ('Class', 'class_'),
            ('Class_ID', 'class_'),
            ('camelCase', 'camel_case'),
            ('ABCdefGhi', 'ab_cdef_ghi'),
        )
        for col_name, expected in tests:
            self.assertEqual(
                self.introspector.make_column_name(col_name, True), expected)

    def test_make_model_name(self):
        tests = (
            ('Table', 'Table'),
            ('table', 'Table'),
            ('table_baz', 'TableBaz'),
            ('foo__bar__baz2', 'FooBarBaz2'),
            ('foo12_3', 'Foo123'),
        )
        for table_name, expected in tests:
            self.assertEqual(
                self.introspector.make_model_name(table_name), expected)

    def test_col_types(self):
        (columns,
         primary_keys,
         foreign_keys,
         model_names,
         indexes) = self.introspector.introspect()

        expected = (
            ('col_types', (
                ('f1', (BigIntegerField, IntegerField), False),
                # There do not appear to be separate constants for the blob and
                # text field types in MySQL's drivers. See GH#1034.
                ('f2', (BlobField, TextField), False),
                ('f3', (BooleanField, IntegerField), False),
                ('f4', CharField, False),
                ('f5', DateField, False),
                ('f6', DateTimeField, False),
                ('f7', DecimalField, False),
                ('f8', (DoubleField, FloatField), False),
                ('f9', FloatField, False),
                ('f10', IntegerField, False),
                ('f11', AutoField, False),
                ('f12', TextField, False),
                ('f13', TimeField, False))),
            ('rel_model', (
                ('col_types_id', ForeignKeyField, False),
                ('col_types_nullable_id', ForeignKeyField, True))),
            ('nugget', (
                ('category_id', ForeignKeyField, False),
                ('category', CharField, False))),
            ('nullable', (
                ('nullable_cf', CharField, True),
                ('nullable_if', IntegerField, True))),
            ('fkpk', (
                ('col_types_id', ForeignKeyField, False),)),
            ('underscores', (
                ('_id', AutoField, False),
                ('_name', CharField, False))),
            ('category', (
                ('name', CharField, False),
                ('parent_id', ForeignKeyField, True))),
        )

        for table_name, expected_columns in expected:
            introspected_columns = columns[table_name]

            for field_name, field_class, is_null in expected_columns:
                if not isinstance(field_class, (list, tuple)):
                    field_class = (field_class,)
                column = introspected_columns[field_name]
                self.assertTrue(column.field_class in field_class,
                                "%s in %s" % (column.field_class, field_class))
                self.assertEqual(column.nullable, is_null)

    def test_foreign_keys(self):
        (columns,
         primary_keys,
         foreign_keys,
         model_names,
         indexes) = self.introspector.introspect()

        self.assertEqual(foreign_keys['col_types'], [])

        rel_model = foreign_keys['rel_model']
        self.assertEqual(len(rel_model), 2)

        fkpk = foreign_keys['fkpk']
        self.assertEqual(len(fkpk), 1)

        fkpk_fk = fkpk[0]
        self.assertEqual(fkpk_fk.table, 'fkpk')
        self.assertEqual(fkpk_fk.column, 'col_types_id')
        self.assertEqual(fkpk_fk.dest_table, 'col_types')
        self.assertEqual(fkpk_fk.dest_column, 'f11')

        category = foreign_keys['category']
        self.assertEqual(len(category), 1)

        category_fk = category[0]
        self.assertEqual(category_fk.table, 'category')
        self.assertEqual(category_fk.column, 'parent_id')
        self.assertEqual(category_fk.dest_table, 'category')
        self.assertEqual(category_fk.dest_column, 'id')

    def test_table_names(self):
        (columns,
         primary_keys,
         foreign_keys,
         model_names,
         indexes) = self.introspector.introspect()

        names = (
            ('col_types', 'ColTypes'),
            ('nullable', 'Nullable'),
            ('rel_model', 'RelModel'),
            ('fkpk', 'Fkpk'))
        for k, v in names:
            self.assertEqual(model_names[k], v)

    def test_column_meta(self):
        (columns,
         primary_keys,
         foreign_keys,
         model_names,
         indexes) = self.introspector.introspect()

        rel_model = columns['rel_model']

        col_types_id = rel_model['col_types_id']
        self.assertEqual(col_types_id.get_field_parameters(), {
            'column_name': "'col_types_id'",
            'model': 'ColTypes',
            'field': "'f11'",
        })

        col_types_nullable_id = rel_model['col_types_nullable_id']
        self.assertEqual(col_types_nullable_id.get_field_parameters(), {
            'column_name': "'col_types_nullable_id'",
            'null': True,
            'backref': "'col_types_col_types_nullable_set'",
            'model': 'ColTypes',
            'field': "'f11'",
        })

        fkpk = columns['fkpk']
        self.assertEqual(fkpk['col_types_id'].get_field_parameters(), {
            'column_name': "'col_types_id'",
            'model': 'ColTypes',
            'primary_key': True,
            'field': "'f11'"})

        category = columns['category']

        parent_id = category['parent_id']
        self.assertEqual(parent_id.get_field_parameters(), {
            'column_name': "'parent_id'",
            'null': True,
            'model': "'self'",
            'field': "'id'",
        })

        nugget = columns['nugget']
        category_fk = nugget['category_id']
        self.assertEqual(category_fk.name, 'category_id')
        self.assertEqual(category_fk.get_field_parameters(), {
            'field': "'id'",
            'model': 'Category',
            'column_name': "'category_id'",
        })

        category = nugget['category']
        self.assertEqual(category.name, 'category')

    def test_fk_on_delete_update(self):
        self.database.execute_sql(
            'CREATE TABLE odu ('
            'id INTEGER PRIMARY KEY, '
            'rel_model_id INTEGER, '
            'FOREIGN KEY (rel_model_id) REFERENCES rel_model (id) '
            'ON DELETE CASCADE ON UPDATE SET NULL)')
        try:
            (columns, primary_keys, foreign_keys, model_names,
             indexes) = self.introspector.introspect()
            params = columns['odu']['rel_model_id'].get_field_parameters()
            self.assertEqual(params.get('on_delete'), "'CASCADE'")
            self.assertEqual(params.get('on_update'), "'SET NULL'")
            self.assertNotIn('attr', params)
        finally:
            self.database.execute_sql('DROP TABLE odu')

    def test_get_field(self):
        (columns,
         primary_keys,
         foreign_keys,
         model_names,
         indexes) = self.introspector.introspect()

        expected = (
            ('col_types', (
                ('f1', ('f1 = BigIntegerField(index=True)',
                        'f1 = IntegerField(index=True)')),
                ('f2', ('f2 = BlobField()', 'f2 = TextField()')),
                ('f4', 'f4 = CharField(max_length=50)'),
                ('f5', 'f5 = DateField()'),
                ('f6', 'f6 = DateTimeField()'),
                ('f7', 'f7 = DecimalField()'),
                ('f10', 'f10 = IntegerField(unique=True)'),
                ('f11', 'f11 = AutoField()'),
                ('f12', ('f12 = TextField()', 'f12 = BlobField()')),
                ('f13', 'f13 = TimeField()'),
            )),
            ('nullable', (
                ('nullable_cf', 'nullable_cf = '
                 'CharField(null=True)'),
                ('nullable_if', 'nullable_if = IntegerField(null=True)'),
            )),
            ('fkpk', (
                ('col_types_id', 'col_types = ForeignKeyField('
                 "column_name='col_types_id', field='f11', model=ColTypes, "
                 'primary_key=True)'),
            )),
            ('nugget', (
                ('category_id', 'category_id = ForeignKeyField('
                 "column_name='category_id', field='id', model=Category)"),
                ('category', 'category = CharField()'),
            )),
            ('rel_model', (
                ('col_types_id', 'col_types = ForeignKeyField('
                 "column_name='col_types_id', field='f11', model=ColTypes)"),
                ('col_types_nullable_id', 'col_types_nullable = '
                 "ForeignKeyField(backref='col_types_col_types_nullable_set', "
                 "column_name='col_types_nullable_id', field='f11', "
                 'model=ColTypes, null=True)'),
            )),
            ('underscores', (
                ('_id', '_id = AutoField()'),
                ('_name', '_name = CharField()'),
            )),
            ('category', (
                ('name', 'name = CharField(max_length=10)'),
                ('parent_id', 'parent = ForeignKeyField('
                 "column_name='parent_id', field='id', model='self', "
                 'null=True)'),
            )),
        )

        for table, field_data in expected:
            for field_name, fields in field_data:
                if not isinstance(fields, tuple):
                    fields = (fields,)
                actual = columns[table][field_name].get_field()
                self.assertTrue(actual in fields,
                                '%s not in %s' % (actual, fields))


class NoPK(TestModel):
    data = CharField()
    class Meta:
        primary_key = False


class NoPKId(TestModel):
    id = IntegerField()
    data = CharField()
    class Meta:
        primary_key = False


class TestReflectNoPK(BaseReflectionTestCase):
    requires = [NoPK, NoPKId]

    def test_no_pk(self):
        models = self.introspector.generate_models()
        NoPK = models['no_pk']
        NoPKId = models['no_pk_id']
        if IS_CRDB:
            # CockroachDB always includes a "rowid".
            self.assertEqual(NoPK._meta.sorted_field_names, ['rowid', 'data'])
            self.assertEqual(NoPKId._meta.sorted_field_names,
                             ['rowid', 'id', 'data'])
        else:
            self.assertEqual(NoPK._meta.sorted_field_names, ['data'])
            self.assertTrue(NoPK._meta.primary_key is False)
            # An "id" column without a constraint is not a key either.
            self.assertEqual(NoPKId._meta.sorted_field_names, ['id', 'data'])
            self.assertTrue(NoPKId._meta.primary_key is False)
            self.assertTrue(isinstance(NoPKId.id, IntegerField))


class EventLog(TestModel):
    data = CharField(constraints=[SQL('DEFAULT \'\'')])
    timestamp = DateTimeField(constraints=[SQL('DEFAULT current_timestamp')])
    flags = IntegerField(constraints=[SQL('DEFAULT 0')])
    misc = TextField(constraints=[SQL('DEFAULT \'foo\'')])


class DefaultVals(TestModel):
    key = CharField(constraints=[SQL('DEFAULT \'foo\'')])
    value = IntegerField(constraints=[SQL('DEFAULT 0')])

    class Meta:
        primary_key = CompositeKey('key', 'value')


class TestReflectDefaultValues(BaseReflectionTestCase):
    requires = [DefaultVals, EventLog]

    @requires_sqlite
    def test_default_values(self):
        models = self.introspector.generate_models()
        default_vals = models['default_vals']

        create_table = (
            'CREATE TABLE IF NOT EXISTS "default_vals" ('
            '"key" VARCHAR(255) NOT NULL DEFAULT \'foo\', '
            '"value" INTEGER NOT NULL DEFAULT 0, '
            'PRIMARY KEY ("key", "value"))')

        # Re-create table using the introspected schema.
        self.assertSQL(default_vals._schema._create_table(), create_table, [])
        default_vals.drop_table()
        default_vals.create_table()

        # Verify that the introspected schema has not changed.
        models = self.introspector.generate_models()
        default_vals = models['default_vals']
        self.assertSQL(default_vals._schema._create_table(), create_table, [])

    @requires_sqlite
    def test_default_values_extended(self):
        models = self.introspector.generate_models()
        eventlog = models['event_log']

        create_table = (
            'CREATE TABLE IF NOT EXISTS "event_log" ('
            '"id" INTEGER NOT NULL PRIMARY KEY, '
            '"data" VARCHAR(255) NOT NULL DEFAULT \'\', '
            '"timestamp" DATETIME NOT NULL DEFAULT current_timestamp, '
            '"flags" INTEGER NOT NULL DEFAULT 0, '
            '"misc" TEXT NOT NULL DEFAULT \'foo\')')

        # Re-create table using the introspected schema.
        self.assertSQL(eventlog._schema._create_table(), create_table, [])
        eventlog.drop_table()
        eventlog.create_table()

        # Verify that the introspected schema has not changed.
        models = self.introspector.generate_models()
        eventlog = models['event_log']
        self.assertSQL(eventlog._schema._create_table(), create_table, [])


class TestReflectionDependencies(BaseReflectionTestCase):
    requires = [User, Tweet]

    def test_generate_dependencies(self):
        models = self.introspector.generate_models(table_names=['tweet'])
        self.assertEqual(set(models), set(('users', 'tweet')))

        IUser = models['users']
        ITweet = models['tweet']

        self.assertEqual(set(ITweet._meta.fields), set((
            'id', 'user', 'content', 'timestamp')))
        self.assertEqual(set(IUser._meta.fields), set(('id', 'username')))
        self.assertTrue(ITweet.user.rel_model is IUser)
        self.assertTrue(ITweet.user.rel_field is IUser.id)

    def test_ignore_backrefs(self):
        models = self.introspector.generate_models(table_names=['users'])
        self.assertEqual(set(models), set(('users',)))


@requires_postgresql
class TestCrossSchemaForeignKey(ModelTestCase):
    def setUp(self):
        super(TestCrossSchemaForeignKey, self).setUp()
        with self.database:
            for query in (
                    'create schema rs1', 'create schema rs2',
                    'create table rs1.author (id serial primary key)',
                    'create table rs2.book (id serial primary key, '
                    'author_id integer not null references rs1.author (id))'):
                self.database.execute_sql(query)

    def tearDown(self):
        with self.database:
            self.database.execute_sql('drop schema rs1 cascade')
            self.database.execute_sql('drop schema rs2 cascade')
        super(TestCrossSchemaForeignKey, self).tearDown()

    def test_cross_schema_foreign_key(self):
        # The FK target is in another schema: warn, leave a plain column.
        introspector = Introspector.from_database(self.database, schema='rs2')
        for kwargs in ({}, {'table_names': ['book']}):
            with warnings.catch_warnings(record=True) as ws:
                warnings.simplefilter('always')
                models = introspector.generate_models(**kwargs)
            self.assertEqual(set(models), set(('book',)))
            self.assertTrue(isinstance(models['book'].author_id,
                                       IntegerField))
            self.assertTrue(any('author' in str(w.message) for w in ws))


@requires_postgresql
class TestReflectSearchPath(ModelTestCase):
    # With no schema given, reflection follows the search path.
    schema = 'rspath'

    def setUp(self):
        super(TestReflectSearchPath, self).setUp()
        for query in (
                'DROP SCHEMA IF EXISTS %s CASCADE' % self.schema,
                'CREATE SCHEMA %s' % self.schema,
                'CREATE TABLE %s.parent (id SERIAL PRIMARY KEY)' % self.schema,
                'CREATE TABLE %s.child (id SERIAL PRIMARY KEY, '
                'parent_id INTEGER REFERENCES %s.parent (id), name TEXT, '
                'tags TEXT[])' % (self.schema, self.schema),
                'CREATE INDEX child_name ON %s.child (name)' % self.schema,
                'SET search_path TO %s' % self.schema):
            self.database.execute_sql(query)

    def tearDown(self):
        try:
            self.database.execute_sql('DROP SCHEMA IF EXISTS %s CASCADE'
                                      % self.schema)
        finally:
            super(TestReflectSearchPath, self).tearDown()

    def test_search_path(self):
        models = generate_models(self.database)
        self.assertEqual(sorted(models), ['child', 'parent'])
        Child = models['child']
        self.assertEqual(Child._meta.sorted_field_names,
                         ['id', 'parent', 'name', 'tags'])
        self.assertTrue(isinstance(Child.id, AutoField))
        self.assertTrue(Child.parent.rel_model is models['parent'])
        self.assertTrue(Child.name.index)
        self.assertEqual(Child.tags.field_type, 'TEXT')
        self.assertEqual(Child.tags.__class__.__name__, 'ArrayField')


class Note(TestModel):
    content = TextField()
    timestamp = DateTimeField(default=datetime.datetime.now)
    status = IntegerField()


class TestReflectViews(BaseReflectionTestCase):
    requires = [Note]

    def setUp(self):
        super(TestReflectViews, self).setUp()
        self.database.execute_sql('CREATE VIEW notes_public AS '
                                  'SELECT content, timestamp FROM note '
                                  'WHERE status = 1 ORDER BY timestamp DESC')

    def tearDown(self):
        self.database.execute_sql('DROP VIEW notes_public')
        super(TestReflectViews, self).tearDown()

    def test_views_ignored_default(self):
        models = self.introspector.generate_models()
        self.assertFalse('notes_public' in models)

    def test_introspect_view(self):
        models = self.introspector.generate_models(include_views=True)
        self.assertTrue('notes_public' in models)

        NotesPublic = models['notes_public']
        self.assertEqual(sorted(NotesPublic._meta.fields),
                         ['content', 'timestamp'])
        self.assertTrue(isinstance(NotesPublic.content, TextField))
        self.assertTrue(isinstance(NotesPublic.timestamp, DateTimeField))

    @skip_if(IS_CRDB, 'crdb does not respect order by in view def')
    def test_introspect_view_integration(self):
        for i, (ct, st) in enumerate([('n1', 1), ('n2', 2), ('n3', 1)]):
            Note.create(content=ct, status=st,
                        timestamp=datetime.datetime(2018, 1, 1 + i))

        NP = self.introspector.generate_models(
            table_names=['notes_public'], include_views=True)['notes_public']
        self.assertEqual([(np.content, np.timestamp) for np in NP.select()], [
            ('n3', datetime.datetime(2018, 1, 3)),
            ('n1', datetime.datetime(2018, 1, 1))])


class TestCyclicalFK(BaseReflectionTestCase):
    def tearDown(self):
        # Raw tables, so ModelTestCase will not clean them up. Leaving them
        # behind makes every later whole-database introspection warn about
        # the cycle.
        for table in ('flow_run_state', 'flow_run'):
            self.database.execute_sql('DROP TABLE IF EXISTS %s' % table)
        super(TestCyclicalFK, self).tearDown()

    @requires_sqlite
    @skip_if(IS_CYSQLITE, 'cysqlite does not implement cursor at the moment.')
    def test_cyclical_fk(self):
        with warnings.catch_warnings():
            warnings.filterwarnings('ignore')
            # NOTE: this schema was provided by a user.
            cursor = self.database.cursor()
            cursor.executescript(
                'CREATE TABLE flow_run_state (id CHAR(36) NOT NULL, '
                'flow_run_id CHAR(36) NOT NULL, '
                'CONSTRAINT pk_flow_run_state PRIMARY KEY (id), '
                'CONSTRAINT fk_flow_run_state__flow_run_id__flow_run '
                'FOREIGN KEY(flow_run_id) REFERENCES flow_run (id) '
                'ON DELETE cascade); '
                'CREATE TABLE flow_run (id CHAR(36) NOT NULL, '
                'state_id CHAR(36) NOT NULL, '
                'CONSTRAINT pk_flow_run PRIMARY KEY (id), '
                'CONSTRAINT fk_flow_run__state_id__flow_run_state '
                'FOREIGN KEY(state_id) REFERENCES flow_run_state (id) '
                'ON DELETE SET NULL);')
            M = self.introspector.generate_models()
        FRS = M['flow_run_state']
        FR = M['flow_run']
        self.assertEqual(sorted(FR._meta.fields), ['id', 'state'])
        self.assertEqual(sorted(FRS._meta.fields), ['flow_run', 'id'])
        self.assertTrue(isinstance(FR.id, CharField))
        self.assertTrue(isinstance(FR.state, ForeignKeyField))
        self.assertTrue(FR.state.rel_model is FRS)
        self.assertTrue(isinstance(FRS.id, CharField))
        self.assertTrue(isinstance(FRS.flow_run, ForeignKeyField))
        self.assertTrue(FRS.flow_run.rel_model is FR)


class Event(TestModel):
    key = TextField()
    timestamp = DateTimeField(index=True)
    metadata = TextField(default='')


class TestInteractiveHelpers(ModelTestCase):
    requires = [Category, Event]

    def test_generate_models(self):
        M = generate_models(self.database)
        self.assertTrue('category' in M)
        self.assertTrue('event' in M)

        def assertFields(m, expected):
            actual = [(f.name, f.field_type) for f in m._meta.sorted_fields]
            self.assertEqual(actual, expected)

        assertFields(M['category'], [('id', 'AUTO'), ('name', 'VARCHAR'),
                                     ('parent', 'INT')])
        assertFields(M['event'], [
            ('id', 'AUTO'),
            ('key', 'TEXT'),
            ('timestamp', 'DATETIME'),
            ('metadata', 'TEXT')])


class Facets(TestModel):
    char50 = CharField(max_length=50)
    dec = DecimalField(max_digits=10, decimal_places=2)
    truthy = BooleanField()
    blob = BlobField()
    dbl = DoubleField()
    small = SmallIntegerField()
    timestamp = DateTimeField(index=True)


class FacetParent(TestModel):
    name = CharField(default='')

class FacetChild(TestModel):
    parent = ForeignKeyField(FacetParent, backref='kids',
                             on_delete='CASCADE', on_update='CASCADE')


@skip_if(IS_CRDB)
class TestReflectionFacets(BaseReflectionTestCase):
    requires = [Facets, FacetParent, FacetChild]

    def test_field_type_parameters(self):
        models = self.introspector.generate_models()
        F = models[Facets._meta.table_name]
        self.assertEqual(F.char50.max_length, 50)
        self.assertEqual(F.dec.max_digits, 10)
        self.assertEqual(F.dec.decimal_places, 2)

    def test_bare_fields_type_parameters(self):
        models = self.introspector.generate_models(bare_fields=True)
        F = models[Facets._meta.table_name]
        self.assertTrue(type(F.char50) is BareField)
        self.assertTrue(type(F.dec) is BareField)

    def test_field_classes(self):
        models = self.introspector.generate_models()
        F = models[Facets._meta.table_name]
        if IS_SQLITE:
            # Truthy/small are stored with INTEGER affinity, dbl as REAL.
            expected = (IntegerField, BlobField, FloatField, IntegerField)
        else:
            expected = (BooleanField, BlobField, DoubleField,
                        SmallIntegerField)
        for name, field_class in zip(('truthy', 'blob', 'dbl', 'small'),
                                     expected):
            self.assertTrue(type(getattr(F, name)) is field_class,
                            '%s: %s' % (name, type(getattr(F, name))))

    def test_reserved_word_index(self):
        models = self.introspector.generate_models()
        F = models[Facets._meta.table_name]
        self.assertTrue(F.timestamp.index)
        self.assertTrue(type(F.timestamp) is DateTimeField)

    def test_fk_actions(self):
        models = self.introspector.generate_models()
        C = models[FacetChild._meta.table_name]
        fk = C._meta.columns['parent_id']
        self.assertEqual(fk.on_delete, 'CASCADE')
        self.assertEqual(fk.on_update, 'CASCADE')

    def test_int_pk_not_promoted(self):
        self.database.execute_sql('DROP TABLE IF EXISTS facet_intpk')
        self.database.execute_sql(
            'CREATE TABLE facet_intpk ('
            'id INTEGER NOT NULL PRIMARY KEY, data TEXT)')
        try:
            models = self.introspector.generate_models(
                table_names=['facet_intpk'])
            pk = models['facet_intpk']._meta.primary_key
            if IS_SQLITE:
                # An INTEGER pk is a rowid alias, i.e. auto-incrementing.
                self.assertTrue(isinstance(pk, AutoField))
            else:
                self.assertFalse(isinstance(pk, AutoField))
                self.assertTrue(pk.primary_key)
        finally:
            self.database.execute_sql('DROP TABLE facet_intpk')

    def test_composite_pk_order(self):
        # Key order, not table order, including the renamed fk column.
        self.database.execute_sql('DROP TABLE IF EXISTS facet_comppk')
        self.database.execute_sql(
            'CREATE TABLE facet_comppk (tag VARCHAR(10) NOT NULL, '
            'parent_id INTEGER NOT NULL, PRIMARY KEY (parent_id, tag), '
            'FOREIGN KEY (parent_id) REFERENCES %s (id))' %
            FacetParent._meta.table_name)
        try:
            models = self.introspector.generate_models(
                table_names=['facet_comppk'])
            pk = models['facet_comppk']._meta.primary_key
            self.assertEqual(pk.field_names, ('parent', 'tag'))
        finally:
            self.database.execute_sql('DROP TABLE facet_comppk')

    @skip_if(IS_MYSQL, 'mysql does not support partial indexes')
    def test_partial_index_skipped(self):
        table = Facets._meta.table_name
        self.database.execute_sql(
            'CREATE INDEX facets_partial ON %s (char50) WHERE dec > 0'
            % table)
        try:
            metadata = self.introspector.introspect(table_names=[table])
            column = metadata.columns[table]['char50']
            self.assertFalse(column.index)
            unhandled = metadata.unhandled_indexes(table)
            self.assertEqual([idx.name for idx in unhandled],
                             ['facets_partial'])
        finally:
            self.database.execute_sql('DROP INDEX facets_partial')

    @skip_if(IS_MYSQL, 'mysql functional indexes are not reflected')
    def test_expression_index_skipped(self):
        table = Facets._meta.table_name
        self.database.execute_sql(
            'CREATE INDEX facets_expr ON %s (LOWER(char50))' % table)
        try:
            metadata = self.introspector.introspect(table_names=[table])
            self.assertFalse(metadata.columns[table]['char50'].index)
            unhandled = metadata.unhandled_indexes(table)
            self.assertEqual([idx.name for idx in unhandled],
                             ['facets_expr'])
        finally:
            self.database.execute_sql('DROP INDEX facets_expr')


@requires_sqlite
class TestColumnNameMapping(BaseReflectionTestCase):
    # Raw tables mirroring the mapping scenario: vendor.supplier_code is a
    # unique non-PK target, incoming.vendor_id references it, detail has a
    # composite primary key and references vendor.id, and the two main
    # tables reference each other through unique business columns.
    vendor_table = 'rm_vendor'
    incoming_table = 'rm_incoming'
    detail_table = 'rm_detail'
    tables = (detail_table, incoming_table, vendor_table)

    mapping = {
        incoming_table: {
            'vendor_id': 'source_vendor',
            'business_no': 'receipt_no'},
        vendor_table: {'supplier_code': 'code'},
    }

    def setUp(self):
        super(TestColumnNameMapping, self).setUp()
        cursor = self.database.cursor()
        cursor.executescript(
            'CREATE TABLE rm_vendor ('
            'id INTEGER NOT NULL PRIMARY KEY, '
            'supplier_code VARCHAR(32) NOT NULL UNIQUE, '
            'preferred_incoming VARCHAR(32) NULL, '
            'CONSTRAINT fk_rm_vendor_pref '
            'FOREIGN KEY (preferred_incoming) '
            'REFERENCES rm_incoming (business_no)); '
            'CREATE TABLE rm_incoming ('
            'id INTEGER NOT NULL PRIMARY KEY, '
            'business_no VARCHAR(32) NOT NULL UNIQUE, '
            'vendor_id VARCHAR(32) NOT NULL, '
            'CONSTRAINT fk_rm_incoming_vendor '
            'FOREIGN KEY (vendor_id) '
            'REFERENCES rm_vendor (supplier_code)); '
            'CREATE TABLE rm_detail ('
            'vendor_id INTEGER NOT NULL, '
            'line_no INTEGER NOT NULL, '
            'qty INTEGER NOT NULL DEFAULT 0, '
            'PRIMARY KEY (vendor_id, line_no), '
            'CONSTRAINT fk_rm_detail_vendor '
            'FOREIGN KEY (vendor_id) REFERENCES rm_vendor (id)); '
            'CREATE INDEX idx_rm_incoming_src_biz '
            'ON rm_incoming (vendor_id, business_no); '
            'CREATE INDEX idx_rm_vendor_code_pref '
            'ON rm_vendor (supplier_code, preferred_incoming);')
        self.database.execute_sql(
            'INSERT INTO rm_vendor (id, supplier_code) VALUES '
            '(1, \'SUP-001\'), (2, \'SUP-002\')')
        self.database.execute_sql(
            'INSERT INTO rm_incoming (id, business_no, vendor_id) VALUES '
            '(10, \'BN-1001\', \'SUP-001\'), '
            '(11, \'BN-1002\', \'SUP-002\')')
        self.database.execute_sql(
            'INSERT INTO rm_detail (vendor_id, line_no, qty) VALUES '
            '(1, 1, 5), (1, 2, 7), (2, 1, 3)')
        self.database.execute_sql(
            'UPDATE rm_vendor SET preferred_incoming = \'BN-1001\' '
            'WHERE id = 1')
        self.database.execute_sql(
            'UPDATE rm_vendor SET preferred_incoming = \'BN-1002\' '
            'WHERE id = 2')

    def tearDown(self):
        for table in self.tables:
            self.database.execute_sql('DROP TABLE IF EXISTS %s' % table)
        super(TestColumnNameMapping, self).tearDown()

    def _index_physical_columns(self, model, field_names):
        for index in model._meta.fields_to_index():
            names = [getattr(expr, 'name', None)
                     for expr in index._expressions]
            if names == field_names:
                return [expr.column_name for expr in index._expressions]
        return None

    def test_normalize_mapping_forms(self):
        normalize = Introspector.normalize_column_names
        self.assertEqual(normalize(None), {})
        self.assertEqual(
            normalize({'t': {'c': 'f'}}), {'t': {'c': 'f'}})
        self.assertEqual(
            normalize({('t', 'c'): 'f'}), {'t': {'c': 'f'}})
        self.assertEqual(
            normalize({'t.c': 'f'}), {'t': {'c': 'f'}})
        for bad in ({'t': 'not-a-map'}, {'t': {'c': '1bad'}},
                     {'t': {'c': 'class'}}, {'t': {'': 'f'}}):
            self.assertRaises(ValueError, normalize, bad)

    def test_mapping_renames_fields_but_keeps_physical_columns(self):
        metadata = self.introspector.introspect(
            table_names=list(self.tables), column_names=self.mapping)
        incoming = metadata.columns[self.incoming_table]
        vendor = metadata.columns[self.vendor_table]
        self.assertEqual(incoming['vendor_id'].name, 'source_vendor')
        self.assertEqual(incoming['business_no'].name, 'receipt_no')
        self.assertEqual(incoming['vendor_id'].column_name, 'vendor_id')
        self.assertEqual(vendor['supplier_code'].name, 'code')
        self.assertEqual(vendor['supplier_code'].column_name,
                         'supplier_code')

        models = self.introspector.generate_models(
            table_names=list(self.tables), column_names=self.mapping)
        Incoming = models[self.incoming_table]
        Vendor = models[self.vendor_table]
        Detail = models[self.detail_table]

        self.assertIn('source_vendor', Incoming._meta.fields)
        self.assertIn('receipt_no', Incoming._meta.fields)
        self.assertNotIn('vendor_id', Incoming._meta.fields)

        fk = Incoming._meta.fields['source_vendor']
        self.assertIsInstance(fk, ForeignKeyField)
        self.assertEqual(fk.column_name, 'vendor_id')
        self.assertIs(fk.rel_model, Vendor)
        self.assertEqual(fk.rel_field.name, 'code')

        code = Vendor._meta.fields['code']
        self.assertEqual(code.column_name, 'supplier_code')
        self.assertTrue(code.unique)

        preferred = Vendor._meta.fields['preferred_incoming']
        self.assertIs(preferred.rel_model, Incoming)
        self.assertEqual(preferred.rel_field.name, 'receipt_no')

        pk = Detail._meta.primary_key
        self.assertIsInstance(pk, CompositeKey)
        self.assertEqual(pk.field_names, ('vendor', 'line_no'))
        pk_columns = [Detail._meta.fields[name].column_name
                      for name in pk.field_names]
        self.assertEqual(pk_columns, ['vendor_id', 'line_no'])

        self.assertIn(
            (['source_vendor', 'receipt_no'], False),
            Incoming._meta.indexes)
        self.assertIn(
            (['code', 'preferred_incoming'], False),
            Vendor._meta.indexes)
        self.assertEqual(
            self._index_physical_columns(
                Incoming, ['source_vendor', 'receipt_no']),
            ['vendor_id', 'business_no'])
        self.assertEqual(
            self._index_physical_columns(
                Vendor, ['code', 'preferred_incoming']),
            ['supplier_code', 'preferred_incoming'])

        insert_sql, _ = Incoming.insert(
            id=99, receipt_no='BN-X', source_vendor='SUP-X').sql()
        self.assertIn('"vendor_id"', insert_sql)
        self.assertIn('"business_no"', insert_sql)
        self.assertNotIn('source_vendor', insert_sql)
        self.assertNotIn('receipt_no', insert_sql)

    def test_mapped_generation_relationships_composite_and_writes(self):
        models = self.introspector.generate_models(
            table_names=[self.incoming_table, self.vendor_table,
                         self.detail_table],
            column_names=self.mapping)
        Incoming = models[self.incoming_table]
        Vendor = models[self.vendor_table]
        Detail = models[self.detail_table]

        incoming = Incoming.get(Incoming.receipt_no == 'BN-1001')
        vendor = incoming.source_vendor
        self.assertIsInstance(vendor, Vendor)
        self.assertEqual(vendor.code, 'SUP-001')
        self.assertEqual(vendor.id, 1)

        vendor1 = Vendor.get(Vendor.id == 1)
        back = vendor1.preferred_incoming
        self.assertIsInstance(back, Incoming)
        self.assertEqual(back.receipt_no, 'BN-1001')
        backrefs = list(vendor1.rm_incoming_vendor_id_rel)
        self.assertEqual(len(backrefs), 1)
        self.assertEqual(backrefs[0].receipt_no, 'BN-1001')

        detail = (Detail.select()
                  .where(Detail.vendor_id == 1, Detail.line_no == 2).get())
        self.assertEqual(detail.qty, 7)

        new_vendor = Vendor.create(id=3, code='SUP-003')
        new_incoming = Incoming.create(
            id=12, receipt_no='BN-1003', source_vendor=new_vendor)
        new_vendor.preferred_incoming = new_incoming
        new_vendor.save()
        row = self.database.execute_sql(
            'SELECT supplier_code, preferred_incoming '
            'FROM rm_vendor WHERE id = 3').fetchone()
        self.assertEqual(row, ('SUP-003', 'BN-1003'))
        row = self.database.execute_sql(
            'SELECT vendor_id, business_no FROM rm_incoming WHERE id = 12'
        ).fetchone()
        self.assertEqual(row, ('SUP-003', 'BN-1003'))
        Detail.create(vendor_id=3, line_no=1, qty=9)
        row = self.database.execute_sql(
            'SELECT qty FROM rm_detail WHERE vendor_id = 3 AND line_no = 1'
        ).fetchone()
        self.assertEqual(row, (9,))

    def test_mapping_does_not_leak_between_reflections(self):
        mapped = self.introspector.generate_models(
            table_names=[self.incoming_table, self.vendor_table,
                         self.detail_table],
            column_names=self.mapping)
        incoming_mapped = mapped[self.incoming_table]
        vendor_mapped = mapped[self.vendor_table]
        self.assertIs(
            incoming_mapped._meta.fields['source_vendor'].rel_model,
            vendor_mapped)

        # A second reflection with the same Introspector and no mapping uses
        # the default derived (old) names and its own model generation.
        legacy = self.introspector.generate_models(
            table_names=[self.detail_table, self.incoming_table,
                         self.vendor_table])
        IncomingOld = legacy[self.incoming_table]
        VendorOld = legacy[self.vendor_table]
        self.assertIn('vendor', IncomingOld._meta.fields)
        self.assertNotIn('source_vendor', IncomingOld._meta.fields)
        old_fk = IncomingOld._meta.fields['vendor']
        self.assertEqual(old_fk.column_name, 'vendor_id')
        self.assertIs(old_fk.rel_model, VendorOld)
        self.assertEqual(old_fk.rel_field.name, 'supplier_code')
        self.assertIn('supplier_code', VendorOld._meta.fields)
        self.assertIs(
            VendorOld._meta.fields['preferred_incoming'].rel_model,
            IncomingOld)

        # Metadata-level calls are isolated as well, and the mapping can be
        # re-applied on the same Introspector.
        plain = self.introspector.introspect(
            table_names=list(self.tables))
        self.assertEqual(
            plain.columns[self.incoming_table]['vendor_id'].name, 'vendor')
        self.assertEqual(
            plain.columns[self.vendor_table]['supplier_code'].name,
            'supplier_code')
        remapped = self.introspector.introspect(
            table_names=list(self.tables), column_names=self.mapping)
        self.assertEqual(
            remapped.columns[self.incoming_table]['vendor_id'].name,
            'source_vendor')

        # Both generations remain usable and keep their own bound fields.
        inc = IncomingOld.get(IncomingOld.business_no == 'BN-1001')
        self.assertEqual(inc.vendor.supplier_code, 'SUP-001')
        self.assertEqual(
            incoming_mapped.get(
                incoming_mapped.receipt_no == 'BN-1002').source_vendor.code,
            'SUP-002')
        self.assertIs(
            incoming_mapped._meta.fields['source_vendor'].rel_model,
            vendor_mapped)
        self.assertIs(
            IncomingOld._meta.fields['vendor'].rel_model, VendorOld)

    def test_colliding_mapping_fails_and_independent_reflection_works(self):
        # Build the two prior generations first.
        mapped = self.introspector.generate_models(
            table_names=list(self.tables), column_names=self.mapping)
        IncomingNew = mapped[self.incoming_table]
        VendorNew = mapped[self.vendor_table]
        legacy = self.introspector.generate_models(
            table_names=list(self.tables))
        IncomingOld = legacy[self.incoming_table]
        VendorOld = legacy[self.vendor_table]

        # Mapping supplier_code onto the existing unmapped `id` field collides.
        bad_mapping = {self.vendor_table: {'supplier_code': 'id'}}
        with self.assertRaises(ValueError):
            self.introspector.generate_models(
                table_names=[self.vendor_table], column_names=bad_mapping)
        with self.assertRaises(ValueError):
            self.introspector.introspect(
                column_names={self.vendor_table: {'missing_col': 'x'}})

        # The failed call must not leave cycle-deferred fields pending.
        pending = [d for d in DeferredForeignKey._unresolved
                   if d.rel_model_name in self.tables]
        self.assertEqual(pending, [])

        # An independent reflection (fresh Introspector via module helper)
        # can read data written through both earlier generations and write.
        independent = generate_models(self.database)
        VendorInd = independent[self.vendor_table]
        IncomingInd = independent[self.incoming_table]
        self.assertIs(
            IncomingInd._meta.fields['vendor'].rel_model, VendorInd)

        VendorNew.create(id=3, code='SUP-003')
        IncomingNew.create(id=12, receipt_no='BN-1003',
                           source_vendor=VendorNew.get(
                               VendorNew.code == 'SUP-003'))
        VendorOld.create(id=4, supplier_code='SUP-004')
        IncomingOld.create(
            id=13, business_no='BN-1004',
            vendor=VendorOld.get(VendorOld.supplier_code == 'SUP-004'))

        self.assertEqual(
            VendorInd.get(VendorInd.supplier_code == 'SUP-003').id, 3)
        self.assertEqual(
            VendorInd.get(VendorInd.supplier_code == 'SUP-004').id, 4)
        self.assertEqual(
            IncomingInd.get(IncomingInd.business_no == 'BN-1003').vendor_id,
            'SUP-003')
        self.assertEqual(
            IncomingInd.get(IncomingInd.business_no == 'BN-1004').vendor_id,
            'SUP-004')

        vendor5 = VendorInd.create(id=5, supplier_code='SUP-005')
        incoming5 = IncomingInd.create(
            id=14, business_no='BN-1005', vendor=vendor5)
        vendor5.preferred_incoming = incoming5
        vendor5.save()
        row = self.database.execute_sql(
            'SELECT vendor_id, business_no FROM rm_incoming WHERE id = 14'
        ).fetchone()
        self.assertEqual(row, ('SUP-005', 'BN-1005'))

        # The deferred cycle edges of the earlier generations still point at
        # their own model classes / mapped target fields.
        self.assertIs(
            IncomingNew._meta.fields['source_vendor'].rel_model, VendorNew)
        self.assertEqual(
            IncomingNew._meta.fields['source_vendor'].rel_field.name, 'code')
        self.assertIs(
            IncomingOld._meta.fields['vendor'].rel_model, VendorOld)
        self.assertEqual(
            IncomingOld._meta.fields['vendor'].rel_field.name,
            'supplier_code')
        self.assertEqual(
            IncomingNew.get(
                IncomingNew.receipt_no == 'BN-1001').source_vendor.code,
            'SUP-001')
        self.assertEqual(
            IncomingOld.get(
                IncomingOld.business_no == 'BN-1001').vendor.supplier_code,
            'SUP-001')
