"""Tests that fields hidden with ``only``/``exclude`` can not be reached by a client in any other way."""
import json

import pytest
from sqlalchemy import Column
from sqlalchemy import ForeignKey
from sqlalchemy import Integer
from sqlalchemy import Unicode
from sqlalchemy.ext.associationproxy import association_proxy
from sqlalchemy.orm import declarative_base
from sqlalchemy.orm import relationship
from sqlalchemy.orm import synonym

from flask_restless import APIManager
from flask_restless import IllegalArgumentError
from flask_restless import ProcessingException
from flask_restless.serialization import DefaultSerializer

from .conftest import BaseTestClass

Base = declarative_base()

TOKEN = 'abc123'
JSONAPI = 'application/vnd.api+json'


class Person(Base):
    __tablename__ = 'person'
    id = Column(Integer, primary_key=True)
    name = Column(Unicode)
    api_token = Column(Unicode)
    token_alias = synonym('api_token')
    password_hash = Column(Unicode)
    totp = relationship('Secret', uselist=False, back_populates='owner')
    articles = relationship('Article', back_populates='author')

    @property
    def password(self):
        raise AttributeError('write only')

    @password.setter
    def password(self, value):
        self.password_hash = f'hashed:{value}'


class Secret(Base):
    """Never exposed through the API."""
    __tablename__ = 'secret'
    id = Column(Integer, primary_key=True)
    seed = Column(Unicode)
    owner_id = Column(Integer, ForeignKey('person.id'))
    owner = relationship('Person', back_populates='totp')


class Article(Base):
    __tablename__ = 'article'
    id = Column(Integer, primary_key=True)
    title = Column(Unicode)
    author_id = Column(Integer, ForeignKey('person.id'))
    author = relationship('Person', back_populates='articles')
    comments = relationship('Comment', back_populates='article')
    comment_notes = association_proxy('comments', 'note')


class Comment(Base):
    __tablename__ = 'comment'
    id = Column(Integer, primary_key=True)
    note = Column(Unicode)
    article_id = Column(Integer, ForeignKey('article.id'))
    article = relationship('Article', back_populates='comments')
    article_title = association_proxy('article', 'title')


class Employee(Base):
    __tablename__ = 'employee'
    id = Column(Integer, primary_key=True)
    kind = Column(Unicode)
    salary = Column(Integer)
    __mapper_args__ = {'polymorphic_on': kind, 'polymorphic_identity': 'employee'}


class Manager(Employee):
    __mapper_args__ = {'polymorphic_identity': 'manager'}


class FieldAccessTestClass(BaseTestClass):

    @pytest.fixture(autouse=True)
    def setup(self):
        self.manager = APIManager(self.app, session=self.session)
        Base.metadata.create_all(bind=self.engine)
        admin = Person(id=1, name='admin', api_token=TOKEN, password_hash='hash1', totp=Secret(id=1, seed='seed'))
        bob = Person(id=2, name='bob', api_token='zzz', password_hash='hash2')
        article = Article(id=1, title='hello', author=admin, comments=[Comment(id=1, note='private')])
        self.session.add_all([admin, bob, article])
        self.session.commit()
        yield
        self.session.rollback()
        Base.metadata.drop_all(bind=self.engine)

    def filter(self, path, *filters):
        return self.client.get(path, query_string={'filter[objects]': json.dumps(filters)}, headers={'Accept': JSONAPI})

    def total(self, path, *filters):
        response = self.filter(path, *filters)
        assert response.status_code == 200, response.json
        return response.json['meta']['total']

    def send(self, method, path, data):
        return self.client.open(path, method=method, data=json.dumps({'data': data}), content_type=JSONAPI, headers={'Accept': JSONAPI})

    def value(self, model, pk, field):
        self.session.expire_all()
        return getattr(self.session.get(model, pk), field)

    @staticmethod
    def assert_error(response, status, detail):
        assert response.status_code == status, response.json
        assert detail in response.json['errors'][0]['detail']


class TestFiltering(FieldAccessTestClass):

    @pytest.fixture(autouse=True)
    def apis(self, setup):
        self.manager.create_api(Person, exclude=['api_token', 'password_hash', 'totp'])
        self.manager.create_api(Article)
        self.manager.create_api(Comment, exclude=['note'])

    @pytest.mark.parametrize('filter_', [
        {'name': 'api_token', 'op': 'like', 'val': 'ab%'},
        {'name': 'api_token', 'op': 'is_not_null'},
        # the hidden field on the right side of the comparison
        {'name': 'name', 'op': 'ne', 'field': 'api_token'},
        # nested into boolean formulas
        {'or': [{'name': 'id', 'op': 'eq', 'val': 1}, {'and': [{'name': 'api_token', 'op': 'like', 'val': 'ab%'}]}]},
        # another name of the same column
        {'name': 'token_alias', 'op': 'like', 'val': 'ab%'},
        # hidden relationship
        {'name': 'totp', 'op': 'has', 'val': {'name': 'seed', 'op': 'like', 'val': 's%'}},
        {'name': 'totp', 'op': 'is_not_null'},
    ])
    def test_hidden_field(self, filter_):
        self.assert_error(self.filter('/api/person', filter_), 400, 'No such field')

    @pytest.mark.parametrize('filter_', [
        {'name': 'api_token', 'op': 'like', 'val': 'ab%'},
        {'name': 'password_hash', 'op': 'like', 'val': 'hash%'},
        # through a hidden relationship, to a model that does not have an API
        {'name': 'totp', 'op': 'has', 'val': {'name': 'seed', 'op': 'like', 'val': 's%'}},
    ])
    def test_hidden_field_of_related_model(self, filter_):
        self.assert_error(self.filter('/api/article', {'name': 'author', 'op': 'has', 'val': filter_}), 400, 'No such field')

    @pytest.mark.parametrize('path, template', [
        ('/api/person', '{"name": "%s", "op": "eq", "val": "x"}'),
        ('/api/person', '{"name": "name", "op": "eq", "field": "%s"}'),
        ('/api/article', '{"name": "author", "op": "has", "val": {"name": "%s", "op": "eq", "val": "x"}}'),
    ])
    def test_hidden_and_unknown_fields_are_indistinguishable(self, path, template):
        hidden = self.filter(path, json.loads(template % 'api_token'))
        unknown = self.filter(path, json.loads(template % 'bogus'))
        assert hidden.status_code == unknown.status_code
        assert hidden.json['errors'][0]['detail'].replace('api_token', 'bogus') == unknown.json['errors'][0]['detail']

    def test_association_proxy_to_hidden_column(self):
        self.assert_error(self.filter('/api/article', {'name': 'comment_notes', 'op': 'eq', 'val': 'private'}), 400, 'No such field')

    def test_related_collection(self):
        filter_ = {'name': 'note', 'op': 'like', 'val': 'p%'}
        self.assert_error(self.filter('/api/article/1/comments', filter_), 400, 'No such field')
        self.assert_error(self.filter('/api/article/1/relationships/comments', filter_), 400, 'No such field')

    def test_relation_changed_by_preprocessor(self):
        def rename(resource_id=None, relation_name=None, **kwargs):
            return resource_id, 'comments'

        self.manager.create_api(Article, collection_name='article2', preprocessors={'GET_RELATION': [rename]})
        filter_ = {'name': 'note', 'op': 'like', 'val': 'p%'}
        self.assert_error(self.filter('/api/article2/1/notes', filter_), 400, 'No such field')
        assert self.total('/api/article2/1/notes', {'name': 'id', 'op': 'eq', 'val': 1}) == 1

    def test_filters_rewritten_by_preprocessors(self):
        def rename(filters=None, **kwargs):
            filters[0]['name'] = 'name'

        self.manager.create_api(Person, collection_name='person2', exclude=['totp'], preprocessors={'GET_COLLECTION': [rename]})
        assert self.total('/api/person2', {'name': 'title', 'op': 'eq', 'val': 'bob'}) == 1

    def test_preprocessors_reject_request_first(self):
        def unauthorized(**kwargs):
            raise ProcessingException(status=401, detail='Unauthorized')

        self.manager.create_api(Person, collection_name='person2', methods=['GET', 'POST'], exclude=['api_token'],
                                preprocessors={'GET_COLLECTION': [unauthorized], 'POST_RESOURCE': [unauthorized]})
        assert self.filter('/api/person2', {'name': 'api_token', 'op': 'eq', 'val': 'x'}).status_code == 401
        assert self.send('POST', '/api/person2', {'type': 'person2', 'attributes': {'api_token': 'x'}}).status_code == 401

    def test_visible_fields(self):
        assert self.total('/api/person', {'name': 'name', 'op': 'eq', 'val': 'admin'}) == 1
        assert self.total('/api/person', {'name': 'id', 'op': 'eq', 'val': 1}) == 1
        assert self.total('/api/article', {'name': 'author', 'op': 'has', 'val': {'name': 'name', 'op': 'eq', 'val': 'admin'}}) == 1
        # Foreign keys are not serialized as attributes, but their value is public as long as the relationship is.
        assert self.total('/api/article', {'name': 'author_id', 'op': 'eq', 'val': 1}) == 1

    def test_filters_added_by_preprocessors_are_trusted(self):
        def only_admins(filters=None, **kwargs):
            filters.append({'name': 'api_token', 'op': 'eq', 'val': TOKEN})

        self.manager.create_api(Person, collection_name='admin', exclude=['api_token', 'totp'], preprocessors={'GET_COLLECTION': [only_admins]})
        assert self.total('/api/admin') == 1


class TestFilteringSettings(FieldAccessTestClass):

    def test_related_model_without_api(self):
        self.manager.create_api(Person)
        self.assert_error(self.filter('/api/person', {'name': 'totp', 'op': 'has', 'val': {'name': 'seed', 'op': 'like', 'val': 's%'}}), 400, 'No such field')

    def test_only(self):
        self.manager.create_api(Person, only=['name'])
        self.assert_error(self.filter('/api/person', {'name': 'api_token', 'op': 'like', 'val': 'a%'}), 400, 'No such field')
        assert self.total('/api/person', {'name': 'name', 'op': 'eq', 'val': 'admin'}, {'name': 'id', 'op': 'eq', 'val': 1}) == 1

    def test_foreign_key_of_hidden_relationship(self):
        self.manager.create_api(Article, exclude=['author'], methods=['GET', 'PATCH'])
        self.assert_error(self.filter('/api/article', {'name': 'author_id', 'op': 'eq', 'val': 1}), 400, 'No such field')
        response = self.send('PATCH', '/api/article/1', {'type': 'article', 'id': '1', 'attributes': {'author_id': 2}})
        self.assert_error(response, 400, 'does not have field')
        assert self.value(Article, 1, 'author_id') == 1

    def test_exclude_in_serializer(self):
        serializer = DefaultSerializer(Person, 'person', self.manager, primary_key='id', exclude=['api_token'])
        self.manager.create_api(Person, serializer=serializer)
        self.assert_error(self.filter('/api/person', {'name': 'api_token', 'op': 'like', 'val': 'a%'}), 400, 'No such field')

    def test_multiple_apis_for_the_same_model(self):
        self.manager.create_api(Person, collection_name='admin', exclude=['totp', 'articles'], methods=['GET', 'PATCH'])
        self.manager.create_api(Person, exclude=['totp', 'articles', 'api_token'], methods=['GET', 'PATCH'])
        filter_ = {'name': 'api_token', 'op': 'like', 'val': 'a%'}
        assert self.total('/api/admin', filter_) == 1
        self.assert_error(self.filter('/api/person', filter_), 400, 'No such field')
        payload = {'type': 'person', 'id': '1', 'attributes': {'api_token': 'changed'}}
        assert self.send('PATCH', '/api/admin/1', payload).status_code == 204
        self.assert_error(self.send('PATCH', '/api/person/1', payload), 400, 'does not have field')

    def test_field_hidden_by_subclass(self):
        self.manager.create_api(Employee)
        self.manager.create_api(Manager, collection_name='manager', exclude=['salary'])
        self.assert_error(self.filter('/api/employee', {'name': 'salary', 'op': 'gt', 'val': 1}), 400, 'No such field')


class TestSorting(FieldAccessTestClass):

    @pytest.fixture(autouse=True)
    def apis(self, setup):
        self.manager.create_api(Person, exclude=['api_token', 'totp'])
        self.manager.create_api(Article)
        self.manager.create_api(Comment)

    @pytest.mark.parametrize('path', [
        '/api/person?sort=api_token',
        '/api/person?sort=name,-api_token',
        '/api/person?sort=totp.seed',
        '/api/article?sort=author.api_token',
        '/api/article?sort=author.totp.seed',
        '/api/person/1/articles?sort=author.api_token',
    ])
    def test_hidden_field(self, path):
        self.assert_error(self.client.get(path), 400, 'No such field')

    def test_visible_field(self):
        response = self.client.get('/api/person?sort=-name')
        assert ['bob', 'admin'] == [person['attributes']['name'] for person in response.json['data']]
        assert self.client.get('/api/article?sort=author.name').status_code == 200


class TestInclusion(FieldAccessTestClass):

    @pytest.fixture(autouse=True)
    def apis(self, setup):
        self.manager.create_api(Person, methods=['GET', 'POST'])
        self.manager.create_api(Article, exclude=['author'], methods=['GET', 'POST'])
        self.manager.create_api(Comment)

    @pytest.mark.parametrize('path', [
        '/api/article?include=author',
        '/api/article/1?include=author',
        '/api/comment/1?include=article.author',
        '/api/person/1/articles?include=author',
        '/api/person/1/articles/1?include=author',
        '/api/comment/1/article?include=author',
        # Not a relationship, and a relationship with a model that does not have an API
        '/api/person/1?include=api_token',
        '/api/person/1?include=totp',
    ])
    def test_hidden_relationship(self, path):
        response = self.client.get(path)
        self.assert_error(response, 400, 'No such relationship')

    def test_post(self):
        response = self.send('POST', '/api/article?include=author', {'type': 'article', 'attributes': {'title': 'new'}})
        self.assert_error(response, 400, 'No such relationship')
        assert self.session.query(Article).count() == 1

    def test_visible_relationship(self):
        document = self.client.get('/api/comment/1?include=article').json
        assert ['article'] == [resource['type'] for resource in document['included']]

    def test_default_includes_are_trusted(self):
        self.manager.create_api(Article, collection_name='article2', exclude=['author'], includes=['author'])
        self.manager.create_api(Person, collection_name='person2', exclude=['totp'])
        assert ['person2'] == [resource['type'] for resource in self.client.get('/api/article2/1').json['included']]


class TestRelationshipEndpoints(FieldAccessTestClass):

    @pytest.fixture(autouse=True)
    def apis(self, setup):
        kwargs = {'methods': ['GET', 'POST', 'PATCH', 'DELETE'], 'allow_to_many_replacement': True, 'allow_delete_from_to_many_relationships': True}
        self.manager.create_api(Person, exclude=['articles'], **kwargs)
        self.manager.create_api(Article, exclude=['author'], **kwargs)

    @pytest.mark.parametrize('path', [
        '/api/person/1/articles',
        '/api/person/1/articles/1',
        '/api/person/1/relationships/articles',
        '/api/article/1/author',
        '/api/article/1/relationships/author',
        # not relationships
        '/api/article/1/title',
        '/api/article/1/relationships/title',
        '/api/article/1/relationships/bogus',
    ])
    def test_fetching(self, path):
        assert self.client.get(path).status_code == 404

    def test_updating(self):
        article = {'type': 'article', 'id': '1'}
        assert self.send('POST', '/api/person/2/relationships/articles', [article]).status_code == 404
        assert self.send('PATCH', '/api/person/2/relationships/articles', [article]).status_code == 404
        assert self.send('PATCH', '/api/person/1/relationships/articles', []).status_code == 404
        assert self.send('DELETE', '/api/person/1/relationships/articles', [article]).status_code == 404
        assert self.send('PATCH', '/api/article/1/relationships/author', {'type': 'person', 'id': '2'}).status_code == 404
        assert self.send('PATCH', '/api/article/1/relationships/author', None).status_code == 404
        assert self.value(Article, 1, 'author_id') == 1


class TestWriting(FieldAccessTestClass):

    @pytest.fixture(autouse=True)
    def apis(self, setup):
        self.manager.create_api(Person, methods=['GET', 'POST', 'PATCH'], exclude=['api_token', 'password_hash', 'articles'],
                                allow_to_many_replacement=True)
        self.manager.create_api(Article)
        self.manager.create_api(Secret)

    @pytest.mark.parametrize('payload', [
        {'attributes': {'api_token': 'pwned'}},
        {'attributes': {'token_alias': 'pwned'}},
        {'relationships': {'articles': {'data': []}}},
        {'attributes': {'articles': []}},
        # a column disguised as a to-one relationship
        {'relationships': {'api_token': {'data': None}}},
    ])
    def test_patch(self, payload):
        response = self.send('PATCH', '/api/person/1', dict(payload, type='person', id='1'))
        assert response.status_code == 400
        assert self.value(Person, 1, 'api_token') == TOKEN
        assert self.value(Article, 1, 'author_id') == 1

    @pytest.mark.parametrize('payload', [
        {'attributes': {'api_token': 'pwned'}},
        {'attributes': {'token_alias': 'pwned'}},
        {'relationships': {'articles': {'data': [{'type': 'article', 'id': '1'}]}}},
        # fields at the top level of the resource object
        {'api_token': 'pwned'},
    ])
    def test_post(self, payload):
        response = self.send('POST', '/api/person', dict(payload, type='person'))
        self.assert_error(response, 400, 'model has no')
        assert self.session.query(Person).count() == 2
        assert self.value(Article, 1, 'author_id') == 1

    def test_plain_property_is_still_writable(self):
        """A Python property that sets a hidden column is a deliberate way of exposing it for writing."""
        response = self.send('POST', '/api/person', {'type': 'person', 'attributes': {'name': 'eve', 'password': 'pw'}})
        assert response.status_code == 201, response.json
        assert self.value(Person, int(response.json['data']['id']), 'password_hash') == 'hashed:pw'

    def test_values_set_by_preprocessors_are_trusted(self):
        def set_token(data=None, **kwargs):
            data['data']['attributes']['api_token'] = 'generated'

        self.manager.create_api(Person, collection_name='person2', methods=['POST', 'PATCH'], exclude=['api_token'],
                                preprocessors={'POST_RESOURCE': [set_token], 'PATCH_RESOURCE': [set_token]})
        response = self.send('POST', '/api/person2', {'type': 'person2', 'attributes': {'name': 'eve'}})
        assert response.status_code == 201, response.json
        assert self.value(Person, int(response.json['data']['id']), 'api_token') == 'generated'
        response = self.send('PATCH', '/api/person2/1', {'type': 'person2', 'id': '1', 'attributes': {}})
        assert response.status_code == 204, response.json
        assert self.value(Person, 1, 'api_token') == 'generated'


class TestWriteOnly(FieldAccessTestClass):

    @pytest.fixture(autouse=True)
    def apis(self, setup):
        self.manager.create_api(Person, methods=['GET', 'POST', 'PATCH'], exclude=['totp', 'articles'], write_only=['api_token'])

    def test_writing(self):
        response = self.send('POST', '/api/person', {'type': 'person', 'attributes': {'name': 'eve', 'api_token': 'new'}})
        assert response.status_code == 201, response.json
        assert 'api_token' not in response.json['data']['attributes']
        assert self.value(Person, int(response.json['data']['id']), 'api_token') == 'new'

        response = self.send('PATCH', '/api/person/1', {'type': 'person', 'id': '1', 'attributes': {'api_token': 'changed'}})
        assert response.status_code == 204, response.json
        assert self.value(Person, 1, 'api_token') == 'changed'

    def test_reading(self):
        assert 'api_token' not in self.client.get('/api/person/1').json['data']['attributes']
        self.assert_error(self.filter('/api/person', {'name': 'api_token', 'op': 'like', 'val': 'a%'}), 400, 'No such field')
        self.assert_error(self.client.get('/api/person?sort=api_token'), 400, 'No such field')

    def test_only(self):
        self.manager.create_api(Person, collection_name='person2', methods=['PATCH'], only=['name'], write_only=['api_token'])
        response = self.send('PATCH', '/api/person2/1', {'type': 'person2', 'id': '1', 'attributes': {'api_token': 'changed'}})
        assert response.status_code == 204, response.json
        response = self.send('PATCH', '/api/person2/1', {'type': 'person2', 'id': '1', 'attributes': {'password_hash': 'changed'}})
        self.assert_error(response, 400, 'does not have field')

    def test_invalid_arguments(self):
        with pytest.raises(AttributeError):
            self.manager.create_api(Person, collection_name='person2', write_only=['bogus'])
        with pytest.raises(IllegalArgumentError):
            self.manager.create_api(Person, collection_name='person2', only=['api_token'], write_only=['api_token'])


class TestAssociationProxies(FieldAccessTestClass):

    def test_writing_through_hidden_relationship(self):
        self.manager.create_api(Article, methods=['GET', 'PATCH'], exclude=['comments', 'author'])
        response = self.send('PATCH', '/api/article/1', {'type': 'article', 'id': '1', 'attributes': {'comment_notes': []}})
        self.assert_error(response, 400, 'does not have field')
        assert self.value(Comment, 1, 'article_id') == 1

    def test_writing_hidden_column_of_related_model(self):
        self.manager.create_api(Article, methods=['GET', 'PATCH'], exclude=['author'])
        self.manager.create_api(Comment, exclude=['note'])
        response = self.send('PATCH', '/api/article/1', {'type': 'article', 'id': '1', 'attributes': {'comment_notes': []}})
        self.assert_error(response, 400, 'does not have field')

    def test_write_only(self):
        self.manager.create_api(Comment, methods=['GET', 'PATCH'], exclude=['article'], write_only=['article_title'])
        response = self.send('PATCH', '/api/comment/1', {'type': 'comment', 'id': '1', 'attributes': {'article_title': 'changed'}})
        assert response.status_code == 204, response.json
        assert self.value(Article, 1, 'title') == 'changed'

    def test_visible_column(self):
        self.manager.create_api(Article, exclude=['author'])
        self.manager.create_api(Comment)
        assert self.total('/api/article', {'name': 'comment_notes', 'op': 'eq', 'val': 'private'}) == 1

    def test_explicitly_allowed(self):
        self.manager.create_api(Comment, exclude=['article'], additional_attributes=['article_title'])
        assert self.total('/api/comment', {'name': 'article_title', 'op': 'eq', 'val': 'hello'}) == 1

    def test_not_explicitly_allowed(self):
        self.manager.create_api(Comment, exclude=['article'])
        self.assert_error(self.filter('/api/comment', {'name': 'article_title', 'op': 'eq', 'val': 'hello'}), 400, 'No such field')
