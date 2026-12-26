ALTER TABLE accreditation.value_added_courses RENAME COLUMN course_type TO type;
ALTER TABLE accreditation.value_added_courses RENAME COLUMN department_s_offering_the_course TO department_school_offering_the_vac;
ALTER TABLE accreditation.value_added_courses RENAME COLUMN resource_person_instructor TO poc;
ALTER TABLE accreditation.faculty_interactions RENAME COLUMN place TO location_place;
ALTER TABLE accreditation.faculty_interactions RENAME COLUMN description TO details_of_interaction;
